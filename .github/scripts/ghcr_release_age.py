#!/usr/bin/env python3
"""Bump ghcr.io images to their newest version that has aged 14 days.

Why this exists: Renovate cannot read release dates from ghcr.io, and with
the repo-wide 14-day minimumReleaseAge it holds every ghcr.io version bump
forever (the "Pending Status Checks" list on the Dependency Dashboard).
Turning the age check off for ghcr.io would drop the supply-chain
quarantine, so this script runs its own.

What "aged" means here: this workflow must have seen the SAME image digest
for that version for at least MIN_AGE_DAYS, and the version must have a
published, non-prerelease GitHub release (also at least MIN_AGE_DAYS old).
The first-seen clock lives in a state file this script reads and writes
(the workflow keeps it on the `ghcr-release-age-state` branch). It is what
makes the quarantine hold up:
  - re-pushing an existing tag with a new image changes its digest, which
    restarts that version's clock (same as Docker Hub's tag_last_pushed);
  - a release's dates and tag name can be edited after the fact, but a
    version we have never seen before starts at day 0 regardless;
  - a version whose release is deleted or turned into a prerelease drops
    out, so a yanked release never gets picked: it fails closed.
Each version keeps its own clock and the highest aged one wins (the rule
Renovate uses where it has dates), so a project that releases more often
than every 14 days still moves forward instead of resetting forever.

For the version it picks, it rewrites the compose tag + digest and, when
the app's umbrel-app.yml tracks that image, the version: field (keeping
any +suffix), so the update surfaces on umbrelOS.

Rolling tags (e.g. bookshelf's `:hardcover`) are skipped; Renovate keeps
handling their digests, and it still handles ghcr.io digest refreshes for
every image.

Stdlib only. Env: STATE_FILE (path to the JSON state; created if missing),
GITHUB_TOKEN (optional locally, raises API rate limits), DRY_RUN=1 to
report without writing app files, GITHUB_STEP_SUMMARY / GITHUB_OUTPUT (set
by Actions).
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

# App folders this updater must never touch: the ghcr.io equivalent of a
# per-image `automerge: false` rule in renovate.json. Update those by hand,
# or with the Dependency Dashboard checkbox.
MANUAL_APPS: set[str] = set()

IMAGE_RE = re.compile(
    r"^(?P<indent>\s*image:\s*)ghcr\.io/(?P<owner>[a-z0-9._-]+)/(?P<name>[a-z0-9._-]+)"
    r":(?P<tag>[^@\s]+)@(?P<digest>sha256:[0-9a-f]{64})(?P<trail>\s*)$",
    re.MULTILINE,
)
SEMVER_RE = re.compile(r"^(v?)(\d+)\.(\d+)\.(\d+)$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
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


def github_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "ghcr-release-age"}
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def is_stable(rel: dict) -> bool:
    return bool(not rel.get("draft") and not rel.get("prerelease") and rel.get("published_at"))


def github_releases(repo: str, current: Version, max_pages: int = 10) -> list[dict]:
    """Recent releases, for discovering NEW candidates. Paged until a page's
    stable versions are all at or below current. GitHub lists releases by
    creation time, not version, so this is a heuristic; versions that
    already have a clock don't rely on it (see github_release_by_tag)."""
    out: list[dict] = []
    for page in range(1, max_pages + 1):
        _, body = http(
            f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}",
            github_headers(),
        )
        batch = json.loads(body)
        out.extend(batch)
        versions = [p[1] for r in batch if is_stable(r) and (p := parse(r.get("tag_name") or ""))]
        if len(batch) < 100 or (versions and max(versions) <= current):
            break
    return out


def github_release_by_tag(repo: str, version: Version) -> dict | None:
    """The stable release for a version, looked up directly (tag with or
    without a leading v; both are checked, since one form may be a
    prerelease), so a version already aging is found wherever it sits in
    the release list. None if neither form is a stable release."""
    for tag in (f"v{fmt(version)}", fmt(version)):
        try:
            _, body = http(
                f"https://api.github.com/repos/{repo}/releases/tags/{tag}", github_headers()
            )
        except urllib.error.HTTPError as err:
            if err.code == 404:
                continue
            raise
        rel = json.loads(body)
        if is_stable(rel):
            return rel
    return None


def ghcr_token(owner: str, name: str) -> str:
    _, body = http(f"https://ghcr.io/token?scope=repository:{owner}/{name}:pull")
    return json.loads(body)["token"]


def ghcr_digest(owner: str, name: str, tag: str, token: str) -> str | None:
    """Digest the tag points to now (the multi-arch index where one exists),
    the same digest Renovate pins. None if the tag doesn't exist."""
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
    return digest if DIGEST_RE.match(digest) else None


def parse(tag: str) -> tuple[str, Version] | None:
    m = SEMVER_RE.match(tag)
    if not m:
        return None
    return m.group(1), (int(m.group(2)), int(m.group(3)), int(m.group(4)))


def fmt(v: Version) -> str:
    return ".".join(map(str, v))


def ts(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def newer_releases(
    repo: str, current: Version, allow_major: bool, tracked: list[str]
) -> list[tuple[Version, dt.datetime]]:
    """(version, published_at) for published, non-prerelease X.Y.Z releases
    above current, newest first: every one found in the recent release
    list, plus every version in `tracked` (those with a clock already),
    each looked up directly so none drops out while it ages."""
    out = {}

    def add(rel: dict | None) -> None:
        if not rel or not is_stable(rel):
            return
        parsed = parse(rel.get("tag_name") or "")
        if not parsed or parsed[1] <= current:
            return
        if not allow_major and parsed[1][0] > current[0]:
            return
        out[parsed[1]] = ts(rel["published_at"])

    for rel in github_releases(repo, current):
        add(rel)
    for key in tracked:
        parsed = parse(key)
        if parsed and parsed[1] not in out and parsed[1] > current:
            add(github_release_by_tag(repo, parsed[1]))
    return sorted(out.items(), reverse=True)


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


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def main() -> int:
    dry_run = os.environ.get("DRY_RUN") == "1"
    state_path = Path(os.environ.get("STATE_FILE", "ghcr-release-age-state.json"))
    state = load_state(state_path)
    new_state: dict = {}
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=MIN_AGE_DAYS)
    root = Path.cwd()
    summary: list[str] = []
    changed: list[str] = []
    errors = checked = 0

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
            if app in MANUAL_APPS:
                summary.append(f"| {app} | `{image}:{tag}` | manual updates only (MANUAL_APPS) |")
                continue
            checked += 1
            prefix, current = parsed
            repo = REPO_OVERRIDES.get(f"{owner}/{name}", f"{owner}/{name}")
            seen_before = state.get(image, {})
            seen: dict = {}
            pick = None
            waiting = []
            try:
                token = ghcr_token(owner, name)
                allow_major = app not in MANUAL_MAJOR_APPS
                tracked = list(seen_before)
                for v, published in newer_releases(repo, current, allow_major, tracked):
                    digest = ghcr_digest(owner, name, prefix + fmt(v), token)
                    if not digest:
                        continue  # release without an image (yet)
                    entry = seen_before.get(fmt(v), {})
                    if entry.get("digest") != digest:
                        entry = {"digest": digest, "first_seen": now.isoformat(timespec="seconds")}
                    seen[fmt(v)] = entry
                    first_seen = ts(entry["first_seen"])
                    if pick is None and published <= cutoff and first_seen <= cutoff:
                        pick = (v, digest, first_seen)
                    elif pick is None:
                        ready = max(published, first_seen) + dt.timedelta(days=MIN_AGE_DAYS)
                        waiting.append(f"{prefix}{fmt(v)} ready {ready.date()}")
            except (urllib.error.URLError, KeyError, ValueError) as err:
                errors += 1
                # Keep clocks through an outage, but keep what this run did
                # observe (a digest change must still restart its clock).
                new_state[image] = {**seen_before, **seen}
                print(f"::warning::{app}: lookup failed for {image} ({repo}): {err}")
                summary.append(f"| {app} | `{image}:{tag}` | lookup failed: {err} |")
                continue

            if not pick:
                new_state[image] = seen
                detail = "; ".join(waiting[:3]) or "no newer release"
                summary.append(f"| {app} | `{image}:{tag}` | up to date ({detail}) |")
                continue

            v, digest, first_seen = pick
            # Keep every clock, the picked one included: the state is saved
            # before the app commit is pushed, and if that push fails the
            # next run must still find this version aged. Once master has
            # the new version, the next run stops tracking it (and anything
            # older) by itself.
            new_state[image] = seen
            new_tag = prefix + fmt(v)
            line = f"{m.group('indent')}{image}:{new_tag}@{digest}{m.group('trail')}"
            text = text[: m.start()] + line + text[m.end() :]
            if not dry_run:
                compose.write_text(text)
            version_line = update_umbrel_version(compose.parent / "umbrel-app.yml", image, v, dry_run)
            age = (now - first_seen).days
            note = f"{tag} → {new_tag} (same digest for {age}d)"
            if version_line:
                note += f"; umbrel-app.yml `{version_line.strip()}`"
            print(f"{app}: {note}")
            summary.append(f"| {app} | `{image}` | **{note}** |")
            changed.append(f"{app}: {image} {tag} -> {new_tag} (digest unchanged for {age} days)")
            # Match offsets are stale now; this repo has one ghcr image per
            # compose file, so stop scanning it.
            break

    state_path.write_text(json.dumps(new_state, indent=2, sort_keys=True) + "\n")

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
