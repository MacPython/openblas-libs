#!/usr/bin/env python3
"""Write a CycloneDX SBOM into a scipy_openblas wheel (PEP 770).

Three steps, because what went into the build is only knowable while
building, and the final wheel only exists after auditwheel/delocate have run:

  snapshot run after the OpenBLAS tree has been patched and edited, just
           before compiling.  Saves the complete diff of the tree against its
           commit -- patch files plus any edits the build scripts make -- so
           the SBOM carries the exact source that was compiled, not a pointer
           to patch files that may have changed or gone by the time anyone
           needs to look.

  collect  run right after OpenBLAS is built, in the build environment.
           Records the OpenBLAS commit, the patches the build applied (from
           sbom-work/applied-patches.txt, written by the patch loops) and the
           snapshot diff, the build configuration,
           the toolchain, and every third-party archive linked statically
           into the library, together with the distribution package (rpm,
           apk, conda, LLVM release) it came from.  Writes a JSON file.

  inject   run on the finished wheel.  Turns that JSON into a CycloneDX 1.6
           document, adds the sha256 of the shipped shared library, and stores
           it as <name>.dist-info/sboms/scipy-openblas.cdx.json, updating
           RECORD.  An SBOM auditwheel already put there is left alone.

Only the standard library is used, since this runs in the manylinux
containers, on macOS and Windows, and in the Android build venv.
"""

import argparse
import base64
import csv
import datetime
import glob
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SBOM_NAME = "scipy-openblas.cdx.json"
# Where the build leaves its records for this script.  Not "build/": on
# Windows the wheel is made with `python -m build` from the repo root,
# and a build/ directory there shadows the PyPA build package.
WORK_DIR = os.path.join(REPO_ROOT, "sbom-work")

LICENSES = {
    "openblas": "BSD-3-Clause",
    "libgfortran": "GPL-3.0-or-later WITH GCC-exception-3.1",
    "flang-rt": "Apache-2.0 WITH LLVM-exception",
}


# --------------------------------------------------------------------------
# helpers

def run(*cmd, cwd=None):
    """Return stripped stdout of cmd, or None if it cannot be run."""
    try:
        out = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, check=True,
                             universal_newlines=True)
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def which(prog):
    """Resolve a compiler given as a name or a path (possibly with args)."""
    if not prog:
        return None
    prog = prog.split()[0]
    path = shutil.which(prog)
    return os.path.realpath(path) if path else None


def os_release():
    info = {}
    try:
        with open("/etc/os-release") as f:
            for line in f:
                key, sep, val = line.strip().partition("=")
                if sep:
                    info[key] = val.strip('"')
    except OSError:
        pass
    return info


def owning_package(path):
    """The distribution package that installed path, as a dict, or None."""
    if not path or not os.path.exists(path):
        return None
    osr = os_release()
    distro = osr.get("ID")
    distro_ver = osr.get("VERSION_ID")
    out = run("rpm", "-qf", "--qf",
              "%{NAME}\t%{EPOCH}\t%{VERSION}\t%{RELEASE}\t%{ARCH}\n", path)
    if out:
        name, epoch, ver, rel, arch = out.splitlines()[0].split("\t")
        evr = "%s-%s" % (ver, rel)
        qual = "arch=%s" % arch
        if epoch not in ("", "(none)"):
            qual += "&epoch=%s" % epoch
        if distro:
            qual += "&distro=%s-%s" % (distro, distro_ver)
        return {"name": name, "version": evr,
                "purl": "pkg:rpm/%s/%s@%s?%s" % (distro or "unknown", name,
                                                  evr, qual)}
    out = run("apk", "info", "--who-owns", path)
    if out:
        # "<path> is owned by gfortran-14.2.0-r6"
        m = re.search(r"is owned by (\S+)-(\d\S*-r\d+)$", out)
        if m:
            name, ver = m.groups()
            arch = run("apk", "--print-arch") or platform.machine()
            return {"name": name, "version": ver,
                    "purl": "pkg:apk/alpine/%s@%s?arch=%s&distro=alpine-%s"
                            % (name, ver, arch, distro_ver)}
    return None


def tool_info(role, prog, version_args=("--version",)):
    path = which(prog)
    if not path:
        return None
    out = run(path, *version_args) or ""
    info = {"role": role, "path": path,
            "version": out.splitlines()[0] if out else None}
    pkg = owning_package(path)
    if pkg:
        info["package"] = pkg
    return info


# --------------------------------------------------------------------------
# snapshot

def snapshot(args):
    """Write `git diff HEAD` of OpenBLAS, including files the patches added.

    New files only show up in a diff once git knows about them, so they are
    marked intent-to-add in a throwaway copy of the index; the real index,
    and so the tree the build uses, is left untouched.
    """
    ob = os.path.join(REPO_ROOT, "OpenBLAS")
    git_index = run("git", "rev-parse", "--git-path", "index", cwd=ob)
    if git_index is None:
        sys.exit("make_sbom: %s is not a git checkout" % ob)
    git_index = os.path.join(ob, git_index)
    fd, tmp_index = tempfile.mkstemp(prefix="sbom-index-")
    os.close(fd)
    try:
        shutil.copyfile(git_index, tmp_index)
        env = dict(os.environ, GIT_INDEX_FILE=tmp_index)
        untracked = subprocess.run(
            ["git", "ls-files", "-z", "--others", "--exclude-standard"],
            cwd=ob, env=env, check=True, stdout=subprocess.PIPE).stdout
        paths = [p for p in untracked.decode().split("\0") if p]
        if paths:
            subprocess.run(["git", "add", "--intent-to-add", "--"] + paths,
                           cwd=ob, env=env, check=True)
        diff = subprocess.run(
            ["git", "-c", "core.quotePath=false", "diff", "--binary",
             "--ignore-submodules", "HEAD"],
            cwd=ob, env=env, check=True, stdout=subprocess.PIPE).stdout
    finally:
        os.unlink(tmp_index)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "wb") as f:
        f.write(diff)
    print("make_sbom: OpenBLAS source diff, %d bytes, in %s"
          % (len(diff), args.out))


# --------------------------------------------------------------------------
# collect

def collect(args):
    ob = os.path.join(REPO_ROOT, "OpenBLAS")
    data = {
        "openblas": {
            "commit": run("git", "rev-parse", "HEAD", cwd=ob),
            "describe": run("git", "describe", "--tags", "--abbrev=8", cwd=ob),
            "patches": [],
        },
        "repo": {
            "commit": os.environ.get("GITHUB_SHA")
                      or run("git", "rev-parse", "HEAD", cwd=REPO_ROOT),
            "describe": run("git", "describe", "--tags", "--always",
                            cwd=REPO_ROOT),
            "url": "https://github.com/%s" % os.environ.get(
                "GITHUB_REPOSITORY", "MacPython/openblas-libs"),
        },
        "ci": {},
        "build": {},
        "host": {"system": platform.system(), "machine": platform.machine(),
                 "release": platform.release()},
        "tools": [],
        "static": [],
    }

    if os.environ.get("GITHUB_RUN_ID"):
        data["ci"] = {
            "run_url": "%s/%s/actions/runs/%s" % (
                os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
                os.environ.get("GITHUB_REPOSITORY"),
                os.environ["GITHUB_RUN_ID"]),
            "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
            "workflow": os.environ.get("GITHUB_WORKFLOW_REF"),
        }

    # Both files are written earlier in the build; a missing one means the
    # build changed shape, and an SBOM without them would be silently wrong.
    with open(args.applied_patches) as f:
        for line in f:
            # The patch loops run inside OpenBLAS/ and log "../patches/x"
            # (posix) or "..\\patches\\x" (Windows).
            name = line.strip().replace("\\", "/")
            if not name:
                continue
            path = os.path.normpath(os.path.join(REPO_ROOT, "OpenBLAS", name))
            data["openblas"]["patches"].append(
                {"name": os.path.relpath(path, REPO_ROOT).replace(os.sep, "/"),
                 "sha256": sha256_file(path)})
    with open(args.source_diff, "rb") as f:
        diff = f.read()
    data["openblas"]["source_diff"] = diff.decode("utf-8", "replace")
    data["openblas"]["source_diff_sha256"] = hashlib.sha256(diff).hexdigest()

    for kv in args.config:
        key, _, val = kv.partition("=")
        data["build"][key] = val

    osr = os_release()
    if osr:
        data["host"]["os"] = osr.get("PRETTY_NAME")
    for var in ("AUDITWHEEL_PLAT", "MACOSX_DEPLOYMENT_TARGET",
                "ANDROID_API_LEVEL", "VCToolsVersion", "WindowsSDKVersion",
                "VSCMD_VER"):
        if os.environ.get(var):
            data["host"][var] = os.environ[var]
    if platform.system() == "Darwin":
        data["host"]["os"] = "macOS " + (run("sw_vers", "-productVersion") or "")
        data["host"]["sdk"] = run("xcrun", "--show-sdk-version")

    for spec in args.tool:
        role, _, prog = spec.partition("=")
        info = tool_info(role, prog)
        if info:
            data["tools"].append(info)

    for spec in args.static:
        # name=path[,key=value...]
        name, _, rest = spec.partition("=")
        fields = rest.split(",")
        path = fields[0]
        entry = {"name": name, "path": path}
        if os.path.exists(path):
            entry["sha256"] = sha256_file(path)
            pkg = owning_package(os.path.realpath(path))
            if pkg:
                entry["package"] = pkg
        for f in fields[1:]:
            k, _, v = f.partition("=")
            entry[k] = v
        if "members_file" in entry:
            with open(entry.pop("members_file")) as f:
                entry["members"] = [ln.split() for ln in f if ln.strip()]
        data["static"].append(entry)

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(data, f, indent=2)
    print("make_sbom: wrote build record %s" % args.out)


# --------------------------------------------------------------------------
# inject

def props(d, prefix):
    return [{"name": prefix + k, "value": str(v)}
            for k, v in sorted(d.items()) if v not in (None, "")]


def make_bom(data, dist_name, dist_version, libs):
    ob = data["openblas"]
    wheel_ref = "pkg:pypi/%s@%s" % (dist_name, dist_version)
    ob_ref = "openblas"

    ob_component = {
        "type": "library",
        "bom-ref": ob_ref,
        "name": "OpenBLAS",
        "version": ob.get("describe") or "unknown",
        "licenses": [{"expression": LICENSES["openblas"]}],
        "externalReferences": [
            {"type": "vcs",
             "url": "https://github.com/OpenMathLib/OpenBLAS"}],
        "description": "OpenBLAS including its bundled reference LAPACK, "
                       "built as a single shared library",
    }
    if ob.get("commit"):
        ob_component["purl"] = (
            "pkg:github/OpenMathLib/OpenBLAS@%s" % ob["commit"])
    if ob["source_diff"]:
        # One combined diff rather than one entry per patch file: it is what
        # was compiled, including edits the build scripts make that are not
        # patch files.  To rebuild the source, check out the commit in the
        # purl and `git apply` this text.  The individual patch files and
        # their hashes are listed in the notes and the metadata properties.
        repo_blob = "%s/blob/%s/" % (data["repo"]["url"],
                                     data["repo"].get("commit") or "main")
        notes = ("Source as compiled: the OpenBLAS commit in the purl plus "
                 "the diff below (sha256 %s). Patch files applied, in "
                 "order: %s. Any other changes in the diff were made by the "
                 "build scripts." % (
                     ob["source_diff_sha256"],
                     ", ".join(repo_blob + p["name"] for p in ob["patches"])
                     or "none"))
        ob_component["pedigree"] = {
            "patches": [{"type": "unofficial", "diff": {"text": {
                "contentType": "text/x-diff",
                "content": ob["source_diff"]}}}],
            "notes": notes,
        }

    components = [ob_component]
    depends = [ob_ref]

    for lib in libs:
        components.append({
            "type": "file",
            "bom-ref": "file:" + lib["path"],
            "name": lib["path"],
            "hashes": [{"alg": "SHA-256", "content": lib["sha256"]}],
            "description": "the shipped OpenBLAS shared library",
        })
        depends.append("file:" + lib["path"])

    for st in data["static"]:
        ref = "static:" + st["name"]
        c = {
            "type": "library",
            "bom-ref": ref,
            "name": st["name"],
            "scope": "required",
            "description": "linked statically into the OpenBLAS shared "
                           "library",
        }
        if st.get("version"):
            c["version"] = st["version"]
        if st.get("license") or st["name"] in LICENSES:
            c["licenses"] = [{"expression": st.get("license")
                              or LICENSES[st["name"]]}]
        if st.get("sha256"):
            c["hashes"] = [{"alg": "SHA-256", "content": st["sha256"]}]
        pkg = st.get("package")
        if pkg:
            c["purl"] = pkg["purl"]
            c.setdefault("version", pkg["version"])
        elif st.get("purl"):
            c["purl"] = st["purl"]
        if st.get("url"):
            c["externalReferences"] = [{"type": "distribution",
                                        "url": st["url"]}]
        path = st["path"]
        if os.path.abspath(path).startswith(REPO_ROOT + os.sep):
            path = os.path.relpath(path, REPO_ROOT).replace(os.sep, "/")
        p = [{"name": "scipy-openblas:path", "value": path}]
        for member, symbol in st.get("members", []):
            p.append({"name": "scipy-openblas:object",
                      "value": "%s (%s)" % (member, symbol)})
        c["properties"] = p
        components.append(c)
        depends.append(ref)

    for t in data["tools"]:
        c = {
            "type": "application",
            "bom-ref": "tool:" + t["role"],
            "name": t["role"],
            "scope": "excluded",
            "description": "build tool, not shipped: " + (t["version"] or ""),
            "properties": [{"name": "scipy-openblas:path",
                            "value": t["path"]}],
        }
        if t.get("package"):
            c["version"] = t["package"]["version"]
            c["purl"] = t["package"]["purl"]
        elif t["version"]:
            m = re.search(r"(\d+\.\d+[\w.\-]*)", t["version"])
            if m:
                c["version"] = m.group(1)
        components.append(c)

    metadata_props = (props(data["repo"], "scipy-openblas:repo:")
                      + props(data["ci"], "scipy-openblas:ci:")
                      + props(data["host"], "scipy-openblas:host:")
                      + props(data["build"], "scipy-openblas:build:")
                      + [{"name": "scipy-openblas:openblas:patch",
                          "value": "%s sha256:%s" % (p["name"], p["sha256"])}
                         for p in ob["patches"]]
                      + [{"name": "scipy-openblas:openblas:source-diff-sha256",
                          "value": ob["source_diff_sha256"]}])

    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    now = (datetime.datetime.fromtimestamp(int(epoch), datetime.timezone.utc)
           if epoch else datetime.datetime.now(datetime.timezone.utc))
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": "urn:uuid:%s" % uuid.uuid4(),
        "version": 1,
        "metadata": {
            "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tools": {"components": [{
                "type": "application", "name": "make_sbom.py",
                "externalReferences": [{
                    "type": "vcs",
                    "url": data["repo"]["url"] + "/blob/main/tools/make_sbom.py"}],
            }]},
            "component": {
                "type": "library",
                "bom-ref": wheel_ref,
                "name": dist_name,
                "version": dist_version,
                "purl": wheel_ref,
                "externalReferences": [
                    {"type": "vcs", "url": data["repo"]["url"]}]
                    + ([{"type": "build-system",
                         "url": data["ci"]["run_url"]}]
                       if data["ci"].get("run_url") else []),
            },
            "properties": metadata_props,
        },
        "components": components,
        "dependencies": [{"ref": wheel_ref, "dependsOn": depends}],
    }


def record_hash(content):
    digest = hashlib.sha256(content).digest()
    return "sha256=" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def inject(args):
    with open(args.record) as f:
        data = json.load(f)
    wheels = []
    for w in args.wheels:
        wheels.extend(glob.glob(w) or [w])
    if not wheels:
        sys.exit("make_sbom: no wheel given")
    for wheel in wheels:
        inject_one(wheel, data)


def inject_one(wheel, data):
    with zipfile.ZipFile(wheel) as zin:
        names = zin.namelist()
        dist_info = next(n.split("/")[0] for n in names
                         if n.split("/")[0].endswith(".dist-info"))
        dist_name, dist_version = dist_info[:-len(".dist-info")].rsplit("-", 1)
        dist_name = dist_name.replace("_", "-")
        libs = []
        for n in names:
            base = n.rsplit("/", 1)[-1]
            # libscipy_openblas64_.so / .dylib, scipy_openblas_64.dll
            if re.match(r"(lib)?scipy_openblas.*\.(so|dylib|dll)$", base) or \
                    re.match(r"libscipy_openblas.*\.so\.", base):
                libs.append({"path": n,
                             "sha256": hashlib.sha256(zin.read(n)).hexdigest()})
        if not libs:
            sys.exit("make_sbom: no scipy_openblas library in %s" % wheel)

        bom = make_bom(data, dist_name, dist_version, libs)
        sbom_path = "%s/sboms/%s" % (dist_info, SBOM_NAME)
        sbom_bytes = (json.dumps(bom, indent=2) + "\n").encode()
        record_path = dist_info + "/RECORD"

        rows = list(csv.reader(io.StringIO(zin.read(record_path).decode())))
        rows = [r for r in rows if r and r[0] not in (sbom_path, record_path)]
        rows.append([sbom_path, record_hash(sbom_bytes), str(len(sbom_bytes))])
        rows.append([record_path, "", ""])
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerows(rows)
        record_bytes = buf.getvalue().encode()

        fd, tmp = tempfile.mkstemp(suffix=".whl",
                                   dir=os.path.dirname(os.path.abspath(wheel)))
        os.close(fd)
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
                for info in zin.infolist():
                    if info.filename in (sbom_path, record_path):
                        continue
                    zout.writestr(info, zin.read(info.filename))
                zout.writestr(sbom_path, sbom_bytes)
                # RECORD goes last, as the wheel spec recommends
                zout.writestr(record_path, record_bytes)
        except BaseException:
            os.unlink(tmp)
            raise
    os.replace(tmp, wheel)
    print("make_sbom: added %s to %s" % (sbom_path, os.path.basename(wheel)))


# --------------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    sub.required = True

    c = sub.add_parser("collect", help="record the build environment")
    c.add_argument("--out", required=True)
    c.add_argument("--tool", action="append", default=[],
                   metavar="ROLE=PROGRAM",
                   help="a build tool, e.g. cc=$CC (repeatable)")
    c.add_argument("--static", action="append", default=[],
                   metavar="NAME=PATH[,KEY=VAL...]",
                   help="a third-party archive linked in statically; keys: "
                        "version, license, purl, url, members_file "
                        "(repeatable)")
    c.add_argument("--config", action="append", default=[],
                   metavar="KEY=VALUE", help="a build setting (repeatable)")
    c.add_argument("--applied-patches", metavar="FILE",
                   default=os.path.join(WORK_DIR, "applied-patches.txt"),
                   help="list of patch files the build applied, one per line")
    c.add_argument("--source-diff", metavar="FILE",
                   default=os.path.join(WORK_DIR, "openblas-source.diff"),
                   help="the diff written by snapshot")
    c.set_defaults(func=collect)

    s = sub.add_parser("snapshot", help="save the diff of the OpenBLAS tree")
    s.add_argument("--out", default=os.path.join(WORK_DIR,
                                                  "openblas-source.diff"))
    s.set_defaults(func=snapshot)

    i = sub.add_parser("inject", help="add the SBOM to wheel(s)")
    i.add_argument("record", help="the JSON written by collect")
    i.add_argument("wheels", nargs="+")
    i.set_defaults(func=inject)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
