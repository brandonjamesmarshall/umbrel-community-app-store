#!/usr/bin/env python3
"""Bump ghcr.io images to their newest release that is at least 14 days old.

Why this exists: Renovate cannot read release dates from ghcr.io, and with
the repo-wide 14-day minimumReleaseAge it holds every ghcr.io version bump
forever (the "Pending Status Checks" list on the Dependency Dashboard).
Turning the age check off for ghcr.io would drop the supply-chain
quarantine, so instead this script dates each version from the upstream
project's GitHub release (`published_at` is set by GitHub and can't be
backdated) and applies the same rule Renovate uses where it does have
dates: take the newest version that is old enough, not just the newest.

For every `ghcr.io/<owner>/<name>:<X.Y.Z>@sha256:...` image in an app's
docker-compose.yml it:
  1. lists the upstream GitHub releases (non-draft, non-prerelease, plain
     X.Y.Z tags) published at least MIN_AGE_DAYS ago,
  2. picks the highest one above the current tag,
  3. resolves that tag's digest on ghcr.io (skipping versions whose image
     doesn't exist),
  4. rewrites the compose tag + digest and, when the app's umbrel-app.yml
     tracks that image, the version: field (keeping any +suffix), so the
     update surfaces on umbrelOS.
A version with no matching GitHub release is never picked: it fails closed.

Rolling tags (e.g. bookshelf's `:hardcover`) are skipped; Renovate keeps
handling their digests, and it still handles ghcr.io digest refreshes for
every image.

Stdlib only. Env: GITHUB_TOKEN (optional locally, raises API rate limits),
DRY_RUN=1 to report without writing, GITHUB_STEP_SUMMARY (set by Actions).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

# Keep in step with minimumReleaseAge in renovate.json.
MIN_AGE_DAYS = 14

# ghcr.io image -> GitHub repo, where they differ. Others map 1:1.
REPO_OVERRIDES = {
    "actions/actions-runner": "actions/runner",
}

# App folders whose major bumps need a human (mirrors the paperless-ngx
# packageRule in renovate.json: majors there need a migration step).
MANUAL_MAJOR_APPS = {
    "brandonjamesmarshall-paperless-ngx",
}

IMAGE_RE = re.compile(
    r"^(?P<indent>\s*image:\s*)ghcr\.io/(?P<owner>[a-z0-9._-]+)/(?P<name>[a-z0-9._-]+)"
    r":(?P<tag>[^@\s]+)@(?P<digest>sha256:[0-9a-f]{64})(?P<trail>\s*)$",
    re.MULTILINE,
)
SEMVER_RE = re.compile(r"^(v?)(\d+)\.(\d+)\.(\d+)$")
MANIFEST_ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)

Version = tuple[int, int, int]


def http(url: str, headers: dict[str, str] | None = None, method: str = "GET"):
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.headers, resp.read()


def github_releases(repo: str) -> list[dict]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ghcr-release-age"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    _, body = http(f"https://api.github.com/repos/{repo}/releases?per_page=100", headers)
    return json.loads(body)


def ghcr_digest(owner: str, name: str, tag: str) -> str | None:
    """Digest the tag points to now (the multi-arch index where one exists),
    the same digest Renovate pins. None if the tag doesn't exist."""
    _, body = http(f"https://ghcr.io/token?scope=repository:{owner}/{name}:pull")
    token = json.loads(body)["token"]
    try:
        headers, _ = http(
            f"https://ghcr.io/v2/{owner}/{name}/manifests/{tag}",
            {"Authorization": f"Bearer {token}", "Accept": MANIFEST_ACCEPT},
            method="HEAD",
        )
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise
    digest = headers.get("Docker-Content-Digest", "")
    return digest if re.fullmatch(r"sha256:[0-9a-f]{64}", digest) else None


def parse(tag: str) -> tuple[str, Version] | None:
    m = SEMVER_RE.match(tag)
    if not m:
        return None
    return m.group(1), (int(m.group(2)), int(m.group(3)), int(m.group(4)))


def fmt(v: Version) -> str:
    return ".".join(map(str, v))


def eligible_releases(repo: str, now: dt.datetime) -> list[tuple[Version, dt.datetime]]:
    """(version, published_at) for releases old enough, newest first."""
    cutoff = now - dt.timedelta(days=MIN_AGE_DAYS)
    out = []
    for rel in github_releases(repo):
        if rel.get("draft") or rel.get("prerelease") or not rel.get("published_at"):
            continue
        parsed = parse(rel.get("tag_name") or "")
        if not parsed:
            continue
        published = dt.datetime.fromisoformat(rel["published_at"].replace("Z", "+00:00"))
        if published <= cutoff:
            out.append((parsed[1], published))
    return sorted(out, reverse=True)


def update_umbrel_version(app_yml: Path, image: str, new: Version, dry_run: bool) -> str | None:
    """Rewrite version: when its renovate comment tracks this image."""
    text = app_yml.read_text()
    pattern = re.compile(
        r"(# renovate: datasource=docker depName=" + re.escape(image) + r"(?:\s\S+)?\s*\n"
        r'version:\s*")(v?)\d+\.\d+\.\d+((?:\+[^"]*)?")'
    )
    m = pattern.search(text)
    if not m:
        return None
    new_line = f"{m.group(1)}{m.group(2)}{fmt(new)}{m.group(3)}"
    if not dry_run:
        app_yml.write_text(text[: m.start()] + new_line + text[m.end() :])
    return new_line.splitlines()[-1]


def main() -> int:
    dry_run = os.environ.get("DRY_RUN") == "1"
    now = dt.datetime.now(dt.timezone.utc)
    root = Path.cwd()
    summary: list[str] = []
    changed: list[str] = []
    errors = 0
    checked = 0

    for compose in sorted(root.glob("brandonjamesmarshall-*/docker-compose.yml")):
        app = compose.parent.name
        text = compose.read_text()
        for m in IMAGE_RE.finditer(text):
            owner, name, tag = m.group("owner"), m.group("name"), m.group("tag")
            image = f"ghcr.io/{owner}/{name}"
            parsed = parse(tag)
            if not parsed:
                summary.append(f"| {app} | `{image}:{tag}` | rolling tag, Renovate handles digests |")
                continue
            prefix, current = parsed
            checked += 1
            repo = REPO_OVERRIDES.get(f"{owner}/{name}", f"{owner}/{name}")
            try:
                candidates = [
                    (v, pub) for v, pub in eligible_releases(repo, now) if v > current
                ]
                if app in MANUAL_MAJOR_APPS:
                    majors = [v for v, _ in candidates if v[0] > current[0]]
                    if majors:
                        print(f"{app}: major {fmt(majors[0])} needs a human, skipping majors")
                    candidates = [(v, p) for v, p in candidates if v[0] == current[0]]
                pick = None
                for v, pub in candidates:
                    digest = ghcr_digest(owner, name, prefix + fmt(v))
                    if digest:
                        pick = (v, pub, digest)
                        break
                    print(f"{app}: {image}:{prefix}{fmt(v)} has a release but no image, trying older")
            except (urllib.error.URLError, KeyError, ValueError) as err:
                errors += 1
                print(f"::warning::{app}: lookup failed for {image} ({repo}): {err}")
                summary.append(f"| {app} | `{image}:{tag}` | lookup failed: {err} |")
                continue

            if not pick:
                summary.append(f"| {app} | `{image}:{tag}` | up to date (no newer release aged {MIN_AGE_DAYS}d) |")
                continue

            v, pub, digest = pick
            new_tag = prefix + fmt(v)
            age = (now - pub).days
            line = f"{m.group('indent')}{image}:{new_tag}@{digest}{m.group('trail')}"
            text = text[: m.start()] + line + text[m.end() :]
            if not dry_run:
                compose.write_text(text)
            version_line = update_umbrel_version(compose.parent / "umbrel-app.yml", image, v, dry_run)
            note = f"{tag} → {new_tag} (released {pub.date()}, {age}d old)"
            if version_line:
                note += f"; umbrel-app.yml `{version_line.strip()}`"
            print(f"{app}: {note}")
            summary.append(f"| {app} | `{image}` | **{note}** |")
            changed.append(f"{app}: {image} {tag} -> {new_tag} (released {pub.date()}, {age} days ago)")
            # The match offsets above are now stale; one ghcr image per
            # compose file is all this repo has, so stop scanning the file.
            break

    report = "\n".join(
        [f"### ghcr.io release-age updates{' (dry run)' if dry_run else ''}", "",
         "| App | Image | Result |", "|---|---|---|", *summary]
    )
    print(report)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(report + "\n")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as fh:
            fh.write("changes<<EOF\n" + "\n".join(changed) + "\nEOF\n")
    # Fail the run only when every lookup failed (e.g. a GitHub API outage),
    # so one broken upstream doesn't block the others.
    return 1 if checked and errors == checked else 0


if __name__ == "__main__":
    sys.exit(main())
