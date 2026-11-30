#!/usr/bin/env python3
"""
Static Maven Repository Sync & External Artifact Mirroring Tool (Legacy GitHub Pages).

Downloads external artifacts declared in `external-artifacts.json` directly into
`maven/`, generates valid POM files, checksums (MD5, SHA-1, SHA-256, SHA-512),
`maven-metadata.xml`, and root `catalog.json` so the repository can be served
directly by GitHub Pages ("Deploy from a branch" -> main / root).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

CHECKSUM_ALGORITHMS = ("md5", "sha1", "sha256", "sha512")
CHECKSUM_SUFFIXES = tuple(f".{alg}" for alg in CHECKSUM_ALGORITHMS)
DEFAULT_BASE_URL = "https://kimseungsu-zzz.github.io/maven"
USER_AGENT = "kimseungsu-zzz-maven-repo-sync/1.0"


def utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def compute_checksums(file_path: Path) -> dict[str, str]:
    hashers = {alg: hashlib.new(alg) for alg in CHECKSUM_ALGORITHMS}
    with file_path.open("rb") as f:
        while chunk := f.read(65536):
            for h in hashers.values():
                h.update(chunk)
    return {alg: h.hexdigest() for alg, h in hashers.items()}


def write_checksums(file_path: Path) -> dict[str, str]:
    digests = compute_checksums(file_path)
    for alg, digest in digests.items():
        checksum_file = file_path.with_name(f"{file_path.name}.{alg}")
        checksum_file.write_text(digest, encoding="utf-8")
    return digests


def is_checksum_file(path: Path) -> bool:
    return path.name.endswith(CHECKSUM_SUFFIXES)


def version_sort_key(version: str) -> tuple:
    """Sort Maven versions semantically (numeric parts numerically, qualifiers before final)."""
    if "-" in version:
        base, qualifier = version.split("-", 1)
        is_final = 0
        q_lower = qualifier.lower()
        if "snapshot" in q_lower:
            q_rank = 0
        elif "alpha" in q_lower:
            q_rank = 1
        elif "beta" in q_lower:
            q_rank = 2
        elif "rc" in q_lower:
            q_rank = 3
        else:
            q_rank = 4
        qual_key = (q_rank, q_lower)
    else:
        base = version
        is_final = 1
        qual_key = (99, "")

    parts: list[tuple[int, int | str]] = []
    for token in re.split(r"[._]", base):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token.lower()))
    return (parts, is_final, qual_key)


def generate_pom_xml(
    group_id: str,
    artifact_id: str,
    version: str,
    packaging: str = "jar",
    name: str | None = None,
    description: str | None = None,
    project_url: str | None = None,
    dependencies: list[dict[str, Any]] | None = None,
) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<project xmlns="http://maven.apache.org/POM/4.0.0"',
        '         xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"',
        '         xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 '
        'https://maven.apache.org/xsd/maven-4.0.0.xsd">',
        "  <modelVersion>4.0.0</modelVersion>",
        f"  <groupId>{xml_escape(group_id)}</groupId>",
        f"  <artifactId>{xml_escape(artifact_id)}</artifactId>",
        f"  <version>{xml_escape(version)}</version>",
        f"  <packaging>{xml_escape(packaging)}</packaging>",
    ]
    if name:
        lines.append(f"  <name>{xml_escape(name)}</name>")
    if description:
        lines.append(f"  <description>{xml_escape(description)}</description>")
    if project_url:
        lines.append(f"  <url>{xml_escape(project_url)}</url>")

    if dependencies:
        lines.append("  <dependencies>")
        for dep in dependencies:
            lines.append("    <dependency>")
            lines.append(f"      <groupId>{xml_escape(str(dep['groupId']))}</groupId>")
            lines.append(f"      <artifactId>{xml_escape(str(dep['artifactId']))}</artifactId>")
            lines.append(f"      <version>{xml_escape(str(dep['version']))}</version>")
            if dep.get("scope"):
                lines.append(f"      <scope>{xml_escape(str(dep['scope']))}</scope>")
            if dep.get("classifier"):
                lines.append(f"      <classifier>{xml_escape(str(dep['classifier']))}</classifier>")
            if dep.get("type"):
                lines.append(f"      <type>{xml_escape(str(dep['type']))}</type>")
            if dep.get("optional"):
                lines.append(f"      <optional>{str(dep['optional']).lower()}</optional>")
            lines.append("    </dependency>")
        lines.append("  </dependencies>")

    lines.append("</project>")
    return "\n".join(lines) + "\n"


def generate_maven_metadata_xml(
    group_id: str,
    artifact_id: str,
    versions: list[str],
    last_updated: str,
) -> str:
    sorted_versions = sorted(versions, key=version_sort_key)
    latest = sorted_versions[-1]
    releases = [v for v in sorted_versions if not v.upper().endswith("-SNAPSHOT")]
    release = releases[-1] if releases else None

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<metadata>",
        f"  <groupId>{xml_escape(group_id)}</groupId>",
        f"  <artifactId>{xml_escape(artifact_id)}</artifactId>",
        "  <versioning>",
        f"    <latest>{xml_escape(latest)}</latest>",
    ]
    if release:
        lines.append(f"    <release>{xml_escape(release)}</release>")
    lines.append("    <versions>")
    for v in sorted_versions:
        lines.append(f"      <version>{xml_escape(v)}</version>")
    lines.append("    </versions>")
    lines.append(f"    <lastUpdated>{last_updated}</lastUpdated>")
    lines.append("  </versioning>")
    lines.append("</metadata>")
    return "\n".join(lines) + "\n"


def download_file(
    url: str,
    dest: Path,
    force: bool = False,
    expected_sha256: str | None = None,
    auth_env: str | None = None,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)

    if not force and dest.exists():
        if expected_sha256:
            actual = compute_checksums(dest)["sha256"]
            if actual.lower() == expected_sha256.lower():
                print(f"  [exists] {dest.name} (sha256 verified)")
                return
        else:
            print(f"  [exists] {dest.name} (use --force to re-download)")
            return

    headers = {"User-Agent": USER_AGENT}
    if auth_env:
        token = os.environ.get(auth_env)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        else:
            print(f"  [warn] authEnv '{auth_env}' is not set in environment", file=sys.stderr)

    last_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read()
            dest.write_bytes(data)
            if expected_sha256:
                actual = compute_checksums(dest)["sha256"]
                if actual.lower() != expected_sha256.lower():
                    dest.unlink(missing_ok=True)
                    raise ValueError(
                        f"SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual}"
                    )
            print(f"  [download] {dest.name} ({len(data):,} bytes) <- {url}")
            return
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            last_err = err
            if attempt < 3:
                wait = attempt * 2
                print(f"  [retry {attempt}/3] {url} failed ({err}); waiting {wait}s...", file=sys.stderr)
                time.sleep(wait)
    raise RuntimeError(f"Failed to download {url}: {last_err}")


def mirror_external_artifacts(
    config_path: Path,
    maven_root: Path,
    force: bool,
    skip_downloads: bool,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    external_meta: dict[tuple[str, str, str], dict[str, Any]] = {}
    if not config_path.exists():
        print(f"No config file found at {config_path}; skipping external mirroring.")
        return external_meta

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    entries = raw.get("artifacts", [])
    if not entries:
        print(f"No external artifacts listed in {config_path}.")
        return external_meta

    print(f"Processing {len(entries)} external artifact(s) from {config_path}...")
    for entry in entries:
        group_id = entry["groupId"].strip()
        artifact_id = entry["artifactId"].strip()
        version = str(entry["version"]).strip()
        packaging = entry.get("packaging", "jar").strip()
        url = entry["url"].strip()
        auth_env = entry.get("authEnv")

        rel_dir = Path(*group_id.split(".")) / artifact_id / version
        target_dir = maven_root / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)

        external_meta[(group_id, artifact_id, version)] = {
            "sourceType": "external",
            "sourceUrl": url,
            "projectUrl": entry.get("projectUrl") or url,
            "name": entry.get("name"),
            "description": entry.get("description"),
            "packaging": packaging,
        }

        if skip_downloads:
            print(f"  [skip] {group_id}:{artifact_id}:{version}")
            continue

        print(f"Mirroring {group_id}:{artifact_id}:{version} ({packaging})")
        main_file = target_dir / f"{artifact_id}-{version}.{packaging}"
        download_file(
            url=url,
            dest=main_file,
            force=force,
            expected_sha256=entry.get("sha256"),
            auth_env=auth_env,
        )

        if entry.get("sourcesUrl"):
            sources_file = target_dir / f"{artifact_id}-{version}-sources.jar"
            download_file(
                url=entry["sourcesUrl"].strip(),
                dest=sources_file,
                force=force,
                expected_sha256=entry.get("sourcesSha256"),
                auth_env=auth_env,
            )

        if entry.get("javadocUrl"):
            javadoc_file = target_dir / f"{artifact_id}-{version}-javadoc.jar"
            download_file(
                url=entry["javadocUrl"].strip(),
                dest=javadoc_file,
                force=force,
                expected_sha256=entry.get("javadocSha256"),
                auth_env=auth_env,
            )

        for classifier, clf_spec in (entry.get("classifiers") or {}).items():
            if isinstance(clf_spec, str):
                clf_url = clf_spec
                clf_ext = packaging
                clf_sha256 = None
            else:
                clf_url = clf_spec["url"]
                clf_ext = clf_spec.get("extension", packaging)
                clf_sha256 = clf_spec.get("sha256")
            clf_file = target_dir / f"{artifact_id}-{version}-{classifier}.{clf_ext}"
            download_file(
                url=clf_url.strip(),
                dest=clf_file,
                force=force,
                expected_sha256=clf_sha256,
                auth_env=auth_env,
            )

        pom_file = target_dir / f"{artifact_id}-{version}.pom"
        if entry.get("pomUrl"):
            download_file(
                url=entry["pomUrl"].strip(),
                dest=pom_file,
                force=force,
                expected_sha256=entry.get("pomSha256"),
                auth_env=auth_env,
            )
        elif force or not pom_file.exists():
            pom_xml = generate_pom_xml(
                group_id=group_id,
                artifact_id=artifact_id,
                version=version,
                packaging=packaging,
                name=entry.get("name"),
                description=entry.get("description"),
                project_url=entry.get("projectUrl") or url,
                dependencies=entry.get("dependencies"),
            )
            pom_file.write_text(pom_xml, encoding="utf-8")
            print(f"  [pom] generated {pom_file.name}")

    return external_meta


def detect_packaging(version_dir: Path, artifact_id: str, version: str) -> str:
    prefix = f"{artifact_id}-{version}."
    for ext in ("jar", "aar", "war", "zip", "klib"):
        if (version_dir / f"{prefix}{ext}").exists():
            return ext
    return "jar"


def index_maven_repository(
    maven_root: Path,
    external_meta: dict[tuple[str, str, str], dict[str, Any]],
    base_url: str,
) -> dict[str, Any]:
    now = utc_now()
    last_updated = now.strftime("%Y%m%d%H%M%S")

    artifacts_map: dict[tuple[str, str], dict[str, Path]] = {}

    if maven_root.exists():
        for dirpath, _dirnames, filenames in os.walk(maven_root):
            current = Path(dirpath)
            rel = current.relative_to(maven_root)
            parts = rel.parts
            if len(parts) < 3:
                continue

            real_files = [
                current / fn
                for fn in filenames
                if not fn.startswith(".")
                and fn not in ("maven-metadata.xml", "index.html")
                and not is_checksum_file(current / fn)
            ]
            if not real_files:
                continue

            version = parts[-1]
            artifact_id = parts[-2]
            group_id = ".".join(parts[:-2])
            artifacts_map.setdefault((group_id, artifact_id), {})[version] = current

    catalog_artifacts: list[dict[str, Any]] = []

    for (group_id, artifact_id), version_dirs in sorted(artifacts_map.items()):
        sorted_versions = sorted(version_dirs.keys(), key=version_sort_key)
        artifact_root = maven_root / Path(*group_id.split(".")) / artifact_id

        metadata_xml = generate_maven_metadata_xml(
            group_id=group_id,
            artifact_id=artifact_id,
            versions=sorted_versions,
            last_updated=last_updated,
        )
        metadata_path = artifact_root / "maven-metadata.xml"
        metadata_path.write_text(metadata_xml, encoding="utf-8")
        write_checksums(metadata_path)

        versions_catalog: list[dict[str, Any]] = []
        artifact_name: str | None = None
        artifact_desc: str | None = None

        for version in reversed(sorted_versions):
            v_dir = version_dirs[version]
            meta = external_meta.get((group_id, artifact_id, version), {})
            if not artifact_name and meta.get("name"):
                artifact_name = meta["name"]
            if not artifact_desc and meta.get("description"):
                artifact_desc = meta["description"]

            pom_path = v_dir / f"{artifact_id}-{version}.pom"
            detected_packaging = meta.get("packaging") or detect_packaging(v_dir, artifact_id, version)
            if not pom_path.exists():
                pom_path.write_text(
                    generate_pom_xml(
                        group_id=group_id,
                        artifact_id=artifact_id,
                        version=version,
                        packaging=detected_packaging,
                    ),
                    encoding="utf-8",
                )

            files_info: list[dict[str, Any]] = []
            for f in sorted(v_dir.iterdir(), key=lambda p: p.name):
                if (
                    not f.is_file()
                    or f.name.startswith(".")
                    or f.name == "index.html"
                    or is_checksum_file(f)
                ):
                    continue
                digests = write_checksums(f)
                rel_web_path = f.relative_to(maven_root).as_posix()
                files_info.append(
                    {
                        "name": f.name,
                        "path": f"maven/{rel_web_path}",
                        "size": f.stat().st_size,
                        "sha1": digests["sha1"],
                        "sha256": digests["sha256"],
                    }
                )

            versions_catalog.append(
                {
                    "version": version,
                    "packaging": detected_packaging,
                    "sourceType": meta.get("sourceType", "local"),
                    "sourceUrl": meta.get("sourceUrl"),
                    "projectUrl": meta.get("projectUrl"),
                    "files": files_info,
                }
            )

        releases = [v for v in sorted_versions if not v.upper().endswith("-SNAPSHOT")]
        catalog_artifacts.append(
            {
                "groupId": group_id,
                "artifactId": artifact_id,
                "name": artifact_name or artifact_id,
                "description": artifact_desc or "",
                "latestVersion": sorted_versions[-1],
                "releaseVersion": releases[-1] if releases else None,
                "metadataPath": f"maven/{'/'.join(group_id.split('.'))}/{artifact_id}/maven-metadata.xml",
                "versions": versions_catalog,
            }
        )

    return {
        "repositoryUrl": base_url.rstrip("/"),
        "generatedAt": now.isoformat(),
        "artifactCount": len(catalog_artifacts),
        "artifacts": catalog_artifacts,
    }


def render_autoindex_html(
    display_path: str,
    entries: list[tuple[str, str, str, str]],
    has_parent: bool = True,
) -> str:
    """Render a classic Apache / Maven Central style `Index of /...` HTML page."""
    title = f"Index of {display_path}"
    lines = [
        "<!DOCTYPE html>",
        "<html>",
        "<head>",
        '  <meta charset="UTF-8">',
        f"  <title>{xml_escape(title)}</title>",
        "</head>",
        "<body>",
        f"<h1>{xml_escape(title)}</h1>",
        "<hr>",
        "<pre>",
    ]
    if has_parent:
        lines.append('<a href="../">../</a>')

    name_width = max((len(label) for label, _, _, _ in entries), default=20)
    name_width = max(name_width + 2, 24)

    for label, href, mtime_str, size_str in entries:
        pad = " " * max(1, name_width - len(label))
        lines.append(
            f'<a href="{xml_escape(href)}">{xml_escape(label)}</a>{pad}{mtime_str}  {size_str:>12}'
        )

    lines.extend(["</pre>", "<hr>", "</body>", "</html>", ""])
    return "\n".join(lines)


def generate_directory_indexes(repo_root: Path, maven_root: Path) -> None:
    """Generate classic `Index of /...` index.html pages for / and every directory in maven/."""
    # Root index.html listing maven/
    maven_mtime = datetime.datetime.fromtimestamp(
        maven_root.stat().st_mtime, tz=datetime.timezone.utc
    ).strftime("%Y-%m-%d %H:%M")
    root_html = render_autoindex_html(
        display_path="/",
        entries=[("maven/", "maven/", maven_mtime, "-")],
        has_parent=False,
    )
    (repo_root / "index.html").write_text(root_html, encoding="utf-8")

    # Directory index.html for maven/ and all subdirectories
    for dirpath, dirnames, filenames in os.walk(maven_root):
        current = Path(dirpath)
        rel = current.relative_to(maven_root)
        if rel == Path("."):
            display_path = "/maven/"
        else:
            display_path = f"/maven/{rel.as_posix()}/"

        visible_dirs = sorted(d for d in dirnames if not d.startswith("."))
        visible_files = sorted(
            f for f in filenames if not f.startswith(".") and f != "index.html"
        )

        entries: list[tuple[str, str, str, str]] = []
        for d in visible_dirs:
            p = current / d
            mtime = datetime.datetime.fromtimestamp(
                p.stat().st_mtime, tz=datetime.timezone.utc
            ).strftime("%Y-%m-%d %H:%M")
            entries.append((f"{d}/", f"{d}/", mtime, "-"))

        for fn in visible_files:
            p = current / fn
            st = p.stat()
            mtime = datetime.datetime.fromtimestamp(
                st.st_mtime, tz=datetime.timezone.utc
            ).strftime("%Y-%m-%d %H:%M")
            entries.append((fn, fn, mtime, str(st.st_size)))

        html = render_autoindex_html(
            display_path=display_path,
            entries=entries,
            has_parent=True,
        )
        (current / "index.html").write_text(html, encoding="utf-8")


def sync_repo(args: argparse.Namespace) -> None:
    repo_root = Path(args.repo_root).resolve()
    config_path = (repo_root / args.config).resolve()
    maven_root = (repo_root / args.maven_dir).resolve()
    maven_root.mkdir(parents=True, exist_ok=True)

    external_meta = mirror_external_artifacts(
        config_path=config_path,
        maven_root=maven_root,
        force=args.force,
        skip_downloads=args.skip_downloads,
    )

    catalog = index_maven_repository(
        maven_root=maven_root,
        external_meta=external_meta,
        base_url=args.base_url,
    )

    generate_directory_indexes(repo_root=repo_root, maven_root=maven_root)
    (repo_root / ".nojekyll").touch(exist_ok=True)

    print(
        f"Sync complete: {catalog['artifactCount']} artifact(s) indexed into {maven_root}"
    )


def publish_local(args: argparse.Namespace) -> None:
    repo_root = Path(args.repo_root).resolve()
    maven_root = (repo_root / args.maven_dir).resolve()
    src_file = Path(args.file).resolve()
    if not src_file.exists():
        sys.exit(f"Error: file not found: {src_file}")

    packaging = args.packaging or src_file.suffix.lstrip(".") or "jar"
    target_dir = maven_root / Path(*args.group_id.split(".")) / args.artifact_id / args.version
    target_dir.mkdir(parents=True, exist_ok=True)

    main_dest = target_dir / f"{args.artifact_id}-{args.version}.{packaging}"
    shutil.copy2(src_file, main_dest)
    print(f"Copied {src_file} -> {main_dest}")

    if args.sources:
        shutil.copy2(Path(args.sources).resolve(), target_dir / f"{args.artifact_id}-{args.version}-sources.jar")
    if args.javadoc:
        shutil.copy2(Path(args.javadoc).resolve(), target_dir / f"{args.artifact_id}-{args.version}-javadoc.jar")

    pom_dest = target_dir / f"{args.artifact_id}-{args.version}.pom"
    if args.pom:
        shutil.copy2(Path(args.pom).resolve(), pom_dest)
    else:
        pom_dest.write_text(
            generate_pom_xml(
                group_id=args.group_id,
                artifact_id=args.artifact_id,
                version=args.version,
                packaging=packaging,
                name=args.name,
                description=args.description,
            ),
            encoding="utf-8",
        )
    print(f"Published local artifact {args.group_id}:{args.artifact_id}:{args.version} into {target_dir}")

    if not args.no_sync:
        sync_args = argparse.Namespace(
            repo_root=args.repo_root,
            config=args.config,
            maven_dir=args.maven_dir,
            base_url=args.base_url,
            force=False,
            skip_downloads=True,
        )
        sync_repo(sync_args)


def add_external(args: argparse.Namespace) -> None:
    repo_root = Path(args.repo_root).resolve()
    config_path = (repo_root / args.config).resolve()

    if config_path.exists():
        data = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        data = {"artifacts": []}

    artifacts = data.setdefault("artifacts", [])
    new_entry: dict[str, Any] = {
        "groupId": args.group_id.strip(),
        "artifactId": args.artifact_id.strip(),
        "version": args.version.strip(),
        "packaging": args.packaging.strip(),
        "url": args.url.strip(),
    }
    if args.name:
        new_entry["name"] = args.name
    if args.description:
        new_entry["description"] = args.description
    if args.sources_url:
        new_entry["sourcesUrl"] = args.sources_url
    if args.javadoc_url:
        new_entry["javadocUrl"] = args.javadoc_url
    if args.pom_url:
        new_entry["pomUrl"] = args.pom_url
    if args.sha256:
        new_entry["sha256"] = args.sha256

    updated = False
    for idx, existing in enumerate(artifacts):
        if (
            existing.get("groupId") == new_entry["groupId"]
            and existing.get("artifactId") == new_entry["artifactId"]
            and str(existing.get("version")) == new_entry["version"]
        ):
            artifacts[idx] = new_entry
            updated = True
            break

    if not updated:
        artifacts.append(new_entry)

    config_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    action = "Updated" if updated else "Added"
    print(f"{action} {new_entry['groupId']}:{new_entry['artifactId']}:{new_entry['version']} in {config_path}")

    if not args.no_sync:
        sync_args = argparse.Namespace(
            repo_root=args.repo_root,
            config=args.config,
            maven_dir=args.maven_dir,
            base_url=args.base_url,
            force=args.force,
            skip_downloads=False,
        )
        sync_repo(sync_args)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sync static GitHub Pages Maven repository with external URL mirroring."
    )
    parser.add_argument("--repo-root", default=".", help="Repository root directory")
    subparsers = parser.add_subparsers(dest="command")

    # sync (default)
    sync_p = subparsers.add_parser("sync", help="Download external artifacts into maven/ and update metadata & catalog.json")
    sync_p.add_argument("--config", default="external-artifacts.json", help="External artifacts JSON path")
    sync_p.add_argument("--maven-dir", default="maven", help="Maven repository directory path")
    sync_p.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Public Maven repository base URL")
    sync_p.add_argument("--force", action="store_true", help="Force re-download even if file already exists")
    sync_p.add_argument("--skip-downloads", action="store_true", help="Skip downloading external URLs (only re-index)")

    # publish-local
    pub_p = subparsers.add_parser("publish-local", help="Add a local JAR/AAR/WAR to maven/ and re-index")
    pub_p.add_argument("--config", default="external-artifacts.json")
    pub_p.add_argument("--maven-dir", default="maven", help="Maven repository directory path")
    pub_p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    pub_p.add_argument("--group-id", required=True)
    pub_p.add_argument("--artifact-id", required=True)
    pub_p.add_argument("--version", required=True)
    pub_p.add_argument("--file", required=True, help="Path to local artifact file (.jar, .aar, etc.)")
    pub_p.add_argument("--packaging", help="Artifact packaging (default: inferred from file extension)")
    pub_p.add_argument("--sources", help="Path to -sources.jar")
    pub_p.add_argument("--javadoc", help="Path to -javadoc.jar")
    pub_p.add_argument("--pom", help="Path to existing .pom file")
    pub_p.add_argument("--name", help="Optional display name")
    pub_p.add_argument("--description", help="Optional description")
    pub_p.add_argument("--no-sync", action="store_true", help="Do not re-index checksums/catalog immediately")

    # add-external
    add_p = subparsers.add_parser("add-external", help="Register an external URL artifact and download it into maven/")
    add_p.add_argument("--config", default="external-artifacts.json")
    add_p.add_argument("--maven-dir", default="maven")
    add_p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    add_p.add_argument("--group-id", required=True)
    add_p.add_argument("--artifact-id", required=True)
    add_p.add_argument("--version", required=True)
    add_p.add_argument("--url", required=True, help="Direct download URL to the artifact (.jar, etc.)")
    add_p.add_argument("--packaging", default="jar")
    add_p.add_argument("--name", help="Optional display name")
    add_p.add_argument("--description", help="Optional description")
    add_p.add_argument("--sources-url", help="Optional direct URL to -sources.jar")
    add_p.add_argument("--javadoc-url", help="Optional direct URL to -javadoc.jar")
    add_p.add_argument("--pom-url", help="Optional direct URL to .pom")
    add_p.add_argument("--sha256", help="Optional expected SHA-256 hex digest")
    add_p.add_argument("--force", action="store_true", help="Force re-download if file already exists")
    add_p.add_argument("--no-sync", action="store_true", help="Only update external-artifacts.json without downloading")

    args = parser.parse_args()
    if args.command is None:
        return parser.parse_args(["sync"])
    return args


def main() -> None:
    args = parse_args()
    if args.command == "sync":
        sync_repo(args)
    elif args.command == "publish-local":
        publish_local(args)
    elif args.command == "add-external":
        add_external(args)
    else:
        sys.exit(f"Unknown command: {args.command}")


if __name__ == "__main__":
    main()
