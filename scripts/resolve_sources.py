#!/usr/bin/env python3
"""Resolve exact LineageOS 24 (diting) sources, Clang toolchain, and WildKernels pins."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

LINEAGE_API_URL = "https://download.lineageos.org/api/v2/devices/diting/builds"
WILDKERNELS_MAIN_YML_URL = (
    "https://raw.githubusercontent.com/WildKernels/GKI_KernelSU_SUSFS/main/.github/workflows/main.yml"
)
BAKASU_REPO_URL = "https://github.com/Baka-SU/BakaSU.git"
SUSFS_REPO_URL = "https://gitlab.com/simonpunk/susfs4ksu.git"
SUSFS_BRANCH = "gki-android12-5.10"
ALLOWED_DOWNLOAD_HOSTS = {
    "download.lineageos.org",
    "mirrorbits.lineageos.org",
    "android.googlesource.com",
    "raw.githubusercontent.com",
}
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CLANG_DIR_RE = re.compile(r"^clang-r(\d+)([a-z]*)$")
DATE_COMPACT_RE = re.compile(r"^\d{8}$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def validate_https_url(url: str, allowed_hosts: set[str] | None = None) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise SystemExit(f"ERROR: invalid or non-HTTPS URL: {url}")
    if allowed_hosts is not None and parsed.hostname not in allowed_hosts:
        raise SystemExit(f"ERROR: disallowed host in URL: {url}")
    return url


def http_get(url: str, headers: dict[str, str] | None = None, timeout: int = 30) -> tuple[int, bytes]:
    req_headers = {"User-Agent": "diting-lineage24-kernel-resolver/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        return exc.code, body


def fetch_json(url: str) -> object:
    validate_https_url(url, ALLOWED_DOWNLOAD_HOSTS)
    status, data = http_get(url)
    if status != 200:
        raise SystemExit(f"ERROR: GET {url} returned HTTP {status}")
    return json.loads(data.decode("utf-8"))


def fetch_text(url: str) -> str:
    validate_https_url(url, ALLOWED_DOWNLOAD_HOSTS)
    status, data = http_get(url)
    if status != 200:
        raise SystemExit(f"ERROR: GET {url} returned HTTP {status}")
    return data.decode("utf-8")


def parse_bool(value: str, name: str) -> bool:
    norm = value.strip().lower()
    if norm == "true":
        return True
    if norm == "false":
        return False
    raise SystemExit(f"ERROR: invalid boolean for {name}: {value!r}")


def normalize_date(raw: str) -> str:
    compact = raw.replace("-", "").strip()
    if not DATE_COMPACT_RE.match(compact):
        raise SystemExit(f"ERROR: invalid date format: {raw!r}")
    return compact


def select_lineage_build(builds: object, requested_date: str) -> dict:
    if not isinstance(builds, list):
        raise SystemExit("ERROR: LineageOS API response is not a list")
    los24 = [b for b in builds if isinstance(b, dict) and str(b.get("version")) == "24.0"]
    if not los24:
        raise SystemExit("ERROR: no LineageOS 24.0 builds found for diting")
    los24.sort(key=lambda b: int(b.get("datetime", 0)), reverse=True)

    if requested_date == "latest":
        return los24[0]

    target = normalize_date(requested_date)
    for build in los24:
        if normalize_date(str(build.get("date", ""))) == target:
            return build
    available = ", ".join(normalize_date(str(b.get("date", ""))) for b in los24)
    raise SystemExit(f"ERROR: LineageOS 24.0 build for {target} not found (available: {available})")


def extract_file_entry(build: dict, filename: str) -> tuple[str, str]:
    files = build.get("files")
    if not isinstance(files, list):
        raise SystemExit("ERROR: build entry missing 'files' list")
    for entry in files:
        if isinstance(entry, dict) and entry.get("filename") == filename:
            url = validate_https_url(str(entry.get("url", "")), ALLOWED_DOWNLOAD_HOSTS)
            sha256 = str(entry.get("sha256", "")).strip().lower()
            if not SHA256_RE.match(sha256):
                raise SystemExit(f"ERROR: invalid sha256 for {filename}: {sha256!r}")
            return url, sha256
    raise SystemExit(f"ERROR: file {filename} missing in LineageOS build {build.get('date')}")


def parse_manifest_revisions(manifest_url: str, expected_sha256: str) -> dict[str, str]:
    validate_https_url(manifest_url, ALLOWED_DOWNLOAD_HOSTS)
    status, data = http_get(manifest_url, timeout=60)
    if status != 200:
        raise SystemExit(f"ERROR: GET {manifest_url} returned HTTP {status}")
    actual_sha256 = hashlib.sha256(data).hexdigest()
    if actual_sha256 != expected_sha256:
        raise SystemExit(
            f"ERROR: build-manifest.xml SHA256 mismatch: expected {expected_sha256}, got {actual_sha256}"
        )

    root = ET.fromstring(data)
    wanted = {
        "LineageOS/android_kernel_xiaomi_sm8450": "kernel_rev",
        "platform/prebuilts/clang/host/linux-x86": "clang_repo_rev",
        "platform/system/tools/mkbootimg": "mkbootimg_rev",
    }
    found: dict[str, str] = {}
    for proj in root.findall("project"):
        name = proj.attrib.get("name", "")
        if name in wanted:
            rev = proj.attrib.get("revision", "").strip().lower()
            if not SHA1_RE.match(rev):
                raise SystemExit(f"ERROR: invalid revision for {name}: {rev!r}")
            found[wanted[name]] = rev

    missing = [name for name, key in wanted.items() if key not in found]
    if missing:
        raise SystemExit(f"ERROR: missing projects in build-manifest.xml: {', '.join(missing)}")
    return found


def resolve_latest_clang(clang_repo_rev: str) -> tuple[str, str]:
    listing_url = (
        f"https://android.googlesource.com/platform/prebuilts/clang/host/linux-x86/+/"
        f"{clang_repo_rev}/?format=TEXT"
    )
    encoded = fetch_text(listing_url)
    listing = base64.b64decode(encoded).decode("utf-8", errors="replace")
    candidates: list[tuple[int, str, str]] = []
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        name = parts[-1].rstrip("/")
        match = CLANG_DIR_RE.match(name)
        if match:
            candidates.append((int(match.group(1)), match.group(2), name))
    if not candidates:
        raise SystemExit(f"ERROR: no clang-r* directory found at revision {clang_repo_rev}")
    candidates.sort(key=lambda item: (item[0], item[1]))
    clang_dir = candidates[-1][2]
    tarball_url = (
        f"https://android.googlesource.com/platform/prebuilts/clang/host/linux-x86/+archive/"
        f"{clang_repo_rev}/{clang_dir}.tar.gz"
    )
    validate_https_url(tarball_url, ALLOWED_DOWNLOAD_HOSTS)
    return clang_dir, tarball_url


def extract_bash_assoc_entry(text: str, var_name: str, key: str) -> str | None:
    block_match = re.search(
        rf"declare\s+-A\s+{re.escape(var_name)}\s*=\s*\((.*?)\)",
        text,
        re.DOTALL,
    )
    if not block_match:
        return None
    entry_match = re.search(
        rf'\[{re.escape(key)}\]\s*=\s*"([0-9a-fA-F]{{40}})"',
        block_match.group(1),
    )
    if not entry_match:
        return None
    return entry_match.group(1).lower()


def resolve_wildkernels_pins() -> tuple[str, str]:
    yml = fetch_text(WILDKERNELS_MAIN_YML_URL)
    bakasu_match = re.search(r'^\s*PIN_BAKASU="([0-9a-fA-F]{40})"', yml, re.MULTILINE)
    if not bakasu_match:
        raise SystemExit("ERROR: PIN_BAKASU not found in WildKernels main.yml")
    bakasu_commit = bakasu_match.group(1).lower()

    susfs_commit = extract_bash_assoc_entry(yml, "PIN_SUSFS_BAKASU", "susfs_commit_android12_5_10")
    if not susfs_commit:
        susfs_commit = extract_bash_assoc_entry(yml, "PIN_SUSFS", "susfs_commit_android12_5_10")
    if not susfs_commit:
        raise SystemExit("ERROR: susfs_commit_android12_5_10 not found in WildKernels main.yml")

    return bakasu_commit, susfs_commit


def git_ls_remote(repo_url: str, ref: str) -> str:
    proc = subprocess.run(
        ["git", "ls-remote", repo_url, ref],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(f"ERROR: git ls-remote failed for {repo_url} {ref}: {proc.stderr.strip()}")
    first_line = proc.stdout.strip().splitlines()
    if not first_line:
        raise SystemExit(f"ERROR: ref {ref} not found in {repo_url}")
    sha = first_line[0].split()[0].strip().lower()
    if not SHA1_RE.match(sha):
        raise SystemExit(f"ERROR: invalid commit SHA from {repo_url}: {sha!r}")
    return sha


def check_release_exists(repo: str, tag: str) -> bool:
    if not REPO_RE.match(repo):
        raise SystemExit(f"ERROR: invalid repo slug: {repo!r}")
    quoted_tag = urllib.parse.quote(tag, safe="")
    url = f"https://api.github.com/repos/{repo}/releases/tags/{quoted_tag}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, body = http_get(url, headers=headers)
    if status == 200:
        return True
    if status == 404:
        # Distinguish a genuine "release tag not found" from an unknown repo.
        try:
            msg = json.loads(body.decode("utf-8")).get("message", "")
        except Exception:
            msg = ""
        if msg == "Not Found":
            return False
        raise SystemExit(f"ERROR: unexpected 404 payload checking {url}: {msg!r}")
    snippet = body.decode("utf-8", errors="replace")[:300]
    raise SystemExit(f"ERROR: GitHub API returned HTTP {status} checking release {tag}: {snippet}")


def write_github_output(path: str, values: dict[str, str]) -> None:
    lines: list[str] = []
    for key, val in values.items():
        if "\n" in val or "\r" in val:
            raise SystemExit(f"ERROR: newline detected in output value for {key}")
        lines.append(f"{key}={val}")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lineage-date", default="latest", help="latest or YYYYMMDD / YYYY-MM-DD")
    parser.add_argument(
        "--component-mode",
        choices=("wildkernels-verified", "latest-tip"),
        default="wildkernels-verified",
    )
    parser.add_argument("--repo", required=True, help="GitHub repo owner/name")
    parser.add_argument("--force", default="false", help="true or false")
    parser.add_argument("--enable-networking", default="false", help="true or false")
    parser.add_argument("--github-output", default="", help="Optional GITHUB_OUTPUT path")
    args = parser.parse_args()

    force = parse_bool(args.force, "--force")
    enable_networking = parse_bool(args.enable_networking, "--enable-networking")

    builds = fetch_json(LINEAGE_API_URL)
    build = select_lineage_build(builds, args.lineage_date)
    date_iso = str(build.get("date", "")).strip()
    date_compact = normalize_date(date_iso)

    boot_url, boot_sha256 = extract_file_entry(build, "boot.img")
    vendor_boot_url, vendor_boot_sha256 = extract_file_entry(build, "vendor_boot.img")
    manifest_url, manifest_sha256 = extract_file_entry(build, "build-manifest.xml")

    revisions = parse_manifest_revisions(manifest_url, manifest_sha256)
    clang_dir, clang_tarball_url = resolve_latest_clang(revisions["clang_repo_rev"])

    if args.component_mode == "wildkernels-verified":
        bakasu_commit, susfs_commit = resolve_wildkernels_pins()
    else:
        bakasu_commit = git_ls_remote(BAKASU_REPO_URL, "refs/heads/main")
        susfs_commit = git_ls_remote(SUSFS_REPO_URL, f"refs/heads/{SUSFS_BRANCH}")

    tag_suffix = "-net" if enable_networking else ""
    release_tag = (
        f"los24-{date_compact}"
        f"-k{revisions['kernel_rev'][:7]}"
        f"-b{bakasu_commit[:7]}"
        f"-s{susfs_commit[:7]}"
        f"{tag_suffix}"
    )

    release_exists = check_release_exists(args.repo, release_tag)
    should_build = force or (not release_exists)

    result = {
        "should_build": "true" if should_build else "false",
        "release_exists": "true" if release_exists else "false",
        "release_tag": release_tag,
        "lineage_date": date_iso,
        "date_compact": date_compact,
        "boot_url": boot_url,
        "boot_sha256": boot_sha256,
        "vendor_boot_url": vendor_boot_url,
        "vendor_boot_sha256": vendor_boot_sha256,
        "manifest_url": manifest_url,
        "manifest_sha256": manifest_sha256,
        "kernel_rev": revisions["kernel_rev"],
        "clang_repo_rev": revisions["clang_repo_rev"],
        "mkbootimg_rev": revisions["mkbootimg_rev"],
        "clang_dir": clang_dir,
        "clang_tarball_url": clang_tarball_url,
        "component_mode": args.component_mode,
        "bakasu_commit": bakasu_commit,
        "susfs_commit": susfs_commit,
        "enable_networking": "true" if enable_networking else "false",
        "force": "true" if force else "false",
    }

    if args.github_output:
        write_github_output(args.github_output, result)

    print(json.dumps(result, indent=2, sort_keys=False))


if __name__ == "__main__":
    main()
