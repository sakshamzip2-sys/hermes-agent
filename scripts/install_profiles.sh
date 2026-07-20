#!/bin/sh
# Safe, reversible profile installer.
#
# Copies each profile template under <repo>/profile_templates/<name>/ into a
# target profiles directory. This is a plain directory copy: it does NOT run
# `hermes profile create` and never mutates any live shared config. It is
# idempotent and non-destructive: a normal re-run leaves an installed profile
# exactly as it is. The explicit engineering control-plane refresh replaces
# only the versioned engineering and engineering-ops control-plane manifests.
#
# Usage:
#   scripts/install_profiles.sh [target_dir]
#   scripts/install_profiles.sh --refresh-engineering-control-plane [target_dir]
#
# Target directory resolution:
#   1. target_dir, if given
#   2. else $HERMES_PROFILES_DIR
#   3. else $HOME/.hermes/profiles
#
# For each template dir <name>, the whole tree is copied to <target>/<name>/
# (SOUL.md, config.yaml, and any skills/ or CONNECTORS.md). If
# <target>/<name>/SOUL.md already exists, that profile is skipped.
#
# Exits 0 on success.

set -eu

# Resolve repo root from this script's location (scripts/ -> repo root).
script_dir=$(cd "$(dirname "$0")" && pwd)
repo_root=$(cd "$script_dir/.." && pwd)
templates_dir="$repo_root/profile_templates"
repo_python="$repo_root/.venv/bin/python"

refresh_engineering=0
if [ "${1:-}" = "--refresh-engineering-control-plane" ]; then
  refresh_engineering=1
  shift
elif [ "${1:-}" != "" ] && [ "${1#--}" != "$1" ]; then
  echo "error: unknown installer option" >&2
  exit 64
fi
if [ "$#" -gt 1 ]; then
  echo "error: expected at most one target directory" >&2
  exit 64
fi

# Resolve target dir: positional argument, then env, then default under HOME.
if [ "$#" -eq 1 ] && [ -n "${1:-}" ]; then
  target="$1"
else
  target="${HERMES_PROFILES_DIR:-$HOME/.hermes/profiles}"
fi

if [ ! -d "$templates_dir" ]; then
  echo "error: no profile_templates dir at $templates_dir" >&2
  exit 1
fi

preflight_repo_venv() {
  if [ ! -x "$repo_python" ]; then
    echo "error: run 'uv sync' in the operator checkout before installing profiles" >&2
    return 1
  fi
  "$repo_python" - "$repo_root" <<'PY'
import sys
from pathlib import Path

expected = Path(sys.argv[1]).resolve() / ".venv"
if Path(sys.prefix).resolve() != expected:
    print("error: repo-local virtualenv interpreter is stale or broken", file=sys.stderr)
    raise SystemExit(1)
PY
}

find_engineering_executable() {
  name=$1
  if [ "${OC_ENGINEERING_ALLOW_PATH_TOOLCHAIN:-}" = "1" ]; then
    candidate=$(command -v "$name" 2>/dev/null) || return 1
  else
    candidate=
    for directory in /usr/bin /usr/local/bin /opt/homebrew/bin /bin
    do
      if [ -x "$directory/$name" ]; then
        candidate="$directory/$name"
        break
      fi
    done
    [ -n "$candidate" ] || return 1
  fi

  # The Python metadata writer resolves this path and validates the canonical
  # regular target before publishing it. Debian exposes python3 and Claude as
  # root-owned symlinks, so rejecting the entrypoint here would disable Maya.
  if [ -f "$candidate" ] && [ -x "$candidate" ]; then
    printf '%s\n' "$candidate"
    return 0
  fi
  return 1
}

write_engineering_review_metadata() {
  runtime_dir=$1
  git_executable=$(find_engineering_executable git) || {
    echo "error: git is required to install the engineering review runtime" >&2
    return 1
  }
  claude_executable=$(find_engineering_executable claude) || {
    echo "error: claude is required to install the engineering review runtime" >&2
    return 1
  }
  bwrap_executable=$(find_engineering_executable bwrap) || {
    echo "error: bwrap is required to install the engineering eval runtime" >&2
    return 1
  }
  ssh_executable=$(find_engineering_executable ssh) || {
    echo "error: ssh is required to install the engineering eval runtime" >&2
    return 1
  }
  scp_executable=$(find_engineering_executable scp) || {
    echo "error: scp is required to install the engineering eval runtime" >&2
    return 1
  }

  "$repo_python" - "$runtime_dir/review-runtime.json" "$repo_root" \
    "$git_executable" "$claude_executable" "$bwrap_executable" \
    "$ssh_executable" "$scp_executable" "$repo_python" <<'PY'
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

SAFE_EXECUTABLE = re.compile(r"^/[A-Za-z0-9._/@%+=:,~-]+$")


def trusted_executable(raw: str) -> str:
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError
    path = path.resolve(strict=True)
    if not SAFE_EXECUTABLE.fullmatch(os.fspath(path)):
        raise ValueError
    metadata = path.lstat()
    parent = path.parent.stat()
    if (
        path.is_symlink()
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid not in {0, os.geteuid()}
        or metadata.st_mode & 0o022
        or not metadata.st_mode & 0o111
        or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid not in {0, os.geteuid()}
        or parent.st_mode & 0o022
    ):
        raise ValueError
    return os.fspath(path)


def trusted_python(raw: str) -> str:
    path = Path(raw)
    if not path.is_absolute() or path.parent.is_symlink():
        raise ValueError
    link = path.lstat()
    parent = path.parent.stat()
    if (
        not (stat.S_ISLNK(link.st_mode) or stat.S_ISREG(link.st_mode))
        or link.st_uid not in {0, os.geteuid()}
        or not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid not in {0, os.geteuid()}
        or parent.st_mode & 0o022
    ):
        raise ValueError
    trusted_executable(os.fspath(path.resolve(strict=True)))
    return os.fspath(path)


metadata_path = Path(sys.argv[1]).resolve()
temporary = metadata_path.with_name(f".{metadata_path.name}.{os.getpid()}.tmp")
try:
    operator_root = Path(sys.argv[2]).resolve(strict=True)
    git_executable = trusted_executable(sys.argv[3])
    control_commit = subprocess.run(
        (
            git_executable,
            "-C",
            os.fspath(operator_root),
            "rev-parse",
            "--verify",
            "HEAD^{commit}",
        ),
        check=True,
        capture_output=True,
        text=True,
        env={"PATH": os.fspath(Path(git_executable).parent)},
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", control_commit):
        raise ValueError
    payload = {
        "schema_version": 1,
        "operator_root": os.fspath(operator_root),
        "approved_control_plane_commit": control_commit,
        "python_executable": trusted_python(sys.argv[8]),
        "git_executable": git_executable,
        "claude_executable": trusted_executable(sys.argv[4]),
        "bwrap_executable": trusted_executable(sys.argv[5]),
        "ssh_executable": trusted_executable(sys.argv[6]),
        "scp_executable": trusted_executable(sys.argv[7]),
    }
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, sort_keys=True, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, metadata_path)
    os.chmod(metadata_path, 0o600)
except (OSError, subprocess.SubprocessError, ValueError):
    temporary.unlink(missing_ok=True)
    print("error: unsafe engineering review runtime metadata", file=sys.stderr)
    raise SystemExit(1)
PY
}

seed_engineering_review_metadata() {
  runtime_dir=$1
  if find_engineering_executable git >/dev/null 2>&1 \
    && find_engineering_executable claude >/dev/null 2>&1 \
    && find_engineering_executable bwrap >/dev/null 2>&1 \
    && find_engineering_executable ssh >/dev/null 2>&1 \
    && find_engineering_executable scp >/dev/null 2>&1
  then
    write_engineering_review_metadata "$runtime_dir"
  else
    rm -f "$runtime_dir/review-runtime.json"
    echo "  warning: engineering runtime is disabled; install Git/Claude/bwrap/SSH/SCP and run the explicit control-plane refresh" >&2
  fi
}

preflight_engineering_control_plane_target() {
  dest=$1
  profile_kind=$2
  "$repo_python" - "$dest" "$profile_kind" <<'PY'
import stat
import sys
from pathlib import Path

dest = Path(sys.argv[1])
profile_kind = sys.argv[2]
profile_skills = {
    "engineering": (
        "eng-pipeline",
        "eng-plan",
        "eng-build",
        "eng-review",
        "eng-security",
        "eng-eval",
    ),
    "engineering-ops": ("eng-deploy", "eng-monitor", "eng-incident"),
}
if profile_kind not in profile_skills:
    print("error: unsupported engineering profile kind", file=sys.stderr)
    raise SystemExit(1)

checks = [
    ("required_dir", dest, f"{profile_kind} profile directory"),
    ("required_file", dest / "SOUL.md", "SOUL.md"),
    ("optional_file", dest / "config.yaml", "config.yaml"),
    ("optional_dir", dest / "skills", "skills"),
]
for skill in profile_skills[profile_kind]:
    skill_dir = dest / "skills" / skill
    checks.extend(
        (
            ("optional_dir", skill_dir, f"skills/{skill}"),
            ("optional_file", skill_dir / "SKILL.md", f"skills/{skill}/SKILL.md"),
        )
    )

if profile_kind == "engineering":
    checks.extend(
        (
            ("optional_dir", dest / "runtime", "runtime"),
            ("optional_file", dest / "runtime" / "eng_review_workflow", "runtime/eng_review_workflow"),
            ("optional_file", dest / "runtime" / "eng_eval", "runtime/eng_eval"),
            ("optional_file", dest / "runtime" / "operator-root", "runtime/operator-root"),
            ("optional_file", dest / "runtime" / "review-runtime.json", "runtime/review-runtime.json"),
            ("optional_dir", dest / "skills" / "eng-pipeline" / "references", "skills/eng-pipeline/references"),
            ("optional_file", dest / "skills" / "eng-pipeline" / "references" / "operator-procedures.md", "skills/eng-pipeline/references/operator-procedures.md"),
            ("optional_dir", dest / "skills" / "eng-review" / "references", "skills/eng-review/references"),
            ("optional_file", dest / "skills" / "eng-review" / "references" / "checklist.md", "skills/eng-review/references/checklist.md"),
            ("optional_dir", dest / "skills" / "eng-review" / "workflows", "skills/eng-review/workflows"),
            ("optional_file", dest / "skills" / "eng-review" / "workflows" / "engineering-review.js", "skills/eng-review/workflows/engineering-review.js"),
            ("optional_dir", dest / "skills" / "eng-eval" / "references", "skills/eng-eval/references"),
            ("optional_file", dest / "skills" / "eng-eval" / "references" / "checklist.md", "skills/eng-eval/references/checklist.md"),
        )
    )


def fail(label: str, requirement: str) -> None:
    print(
        f"error: engineering control-plane destination is unsafe: {label} {requirement}",
        file=sys.stderr,
    )
    raise SystemExit(1)


for kind, path, label in checks:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if kind == "required_dir":
            fail(label, "must already exist as a real directory")
        if kind == "required_file":
            fail(label, "must already exist as a regular file")
        continue
    if stat.S_ISLNK(metadata.st_mode):
        if "dir" in kind:
            fail(label, "must be a real directory")
        fail(label, "must be a regular file when present")
    if "dir" in kind:
        if not stat.S_ISDIR(metadata.st_mode):
            if kind == "required_dir":
                fail(label, "must already exist as a real directory")
            fail(label, "must be a real directory when present")
        continue
    if not stat.S_ISREG(metadata.st_mode):
        if kind == "required_file":
            fail(label, "must already exist as a regular file")
        fail(label, "must be a regular file when present")
PY
}

migrate_engineering_eval_config() {
  config_file=$1
  source_config=$2
  if [ ! -f "$config_file" ]; then
    return 0
  fi
  if [ -L "$config_file" ]; then
    echo "error: engineering config destination is unsafe" >&2
    return 1
  fi
  "$repo_python" - "$config_file" "$source_config" <<'PY'
import os
import re
import stat
import sys
from pathlib import Path

try:
    from ruamel.yaml import YAML
    from ruamel.yaml.nodes import MappingNode, ScalarNode
except ImportError:
    print("error: repo-local YAML parser is unavailable", file=sys.stderr)
    raise SystemExit(1)

path = Path(sys.argv[1])
source_path = Path(sys.argv[2])
try:
    metadata = path.lstat()
    if path.is_symlink() or not stat.S_ISREG(metadata.st_mode):
        raise ValueError
    text = path.read_text(encoding="utf-8")
    source_text = source_path.read_text(encoding="utf-8")
except (OSError, UnicodeDecodeError, ValueError):
    print("error: unsafe engineering config destination", file=sys.stderr)
    raise SystemExit(1)

KEY_LINE = re.compile(r"^(?P<indent> *)(?P<key>[A-Za-z_][A-Za-z0-9_]*):(?P<trailing>.*)$")
KEY_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
COMMENT_ONLY = re.compile(r"[ \t]*(?:#.*)?$")
MERGE_TAG = "tag:yaml.org,2002:merge"
STR_TAG = "tag:yaml.org,2002:str"


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def parse_yaml_node(value: str, label: str) -> MappingNode | None:
    yaml = YAML(typ="rt")
    yaml.allow_duplicate_keys = True
    try:
        node = yaml.compose(value)
    except Exception as exc:
        fail(f"{label} is not valid YAML: {exc}")
    if node is None:
        return None
    if not isinstance(node, MappingNode):
        fail(f"{label} must be a mapping document")
    return node


def mapping_entries(node: MappingNode, key: str) -> list[tuple[ScalarNode, object]]:
    entries = []
    for key_node, value_node in node.value:
        if (
            isinstance(key_node, ScalarNode)
            and key_node.tag in {STR_TAG, MERGE_TAG}
            and key_node.value == key
        ):
            entries.append((key_node, value_node))
    return entries


def reject_anchors_and_merges(node: object, block_name: str) -> None:
    if getattr(node, "anchor", None):
        fail(f"{block_name} must not use YAML anchors, aliases, or merge keys")
    if isinstance(node, MappingNode):
        for key_node, value_node in node.value:
            if getattr(key_node, "tag", None) == MERGE_TAG or (
                isinstance(key_node, ScalarNode) and key_node.value == "<<"
            ):
                fail(f"{block_name} must not use YAML anchors, aliases, or merge keys")
            reject_anchors_and_merges(key_node, block_name)
            reject_anchors_and_merges(value_node, block_name)
    elif hasattr(node, "value") and isinstance(getattr(node, "value"), list):
        for child in node.value:
            reject_anchors_and_merges(child, block_name)


def validate_direct_mapping(node: MappingNode, block_name: str) -> None:
    seen: set[str] = set()
    for key_node, value_node in node.value:
        if (
            not isinstance(key_node, ScalarNode)
            or key_node.tag != STR_TAG
            or not KEY_NAME.fullmatch(key_node.value)
        ):
            fail(f"{block_name} contains structurally unsafe keys")
        if key_node.value in seen:
            fail(f"duplicate {block_name}.{key_node.value} keys")
        seen.add(key_node.value)
        reject_anchors_and_merges(value_node, block_name)


def validate_engineering_eval_structure(value: str, label: str) -> None:
    root = parse_yaml_node(value, label)
    if root is None:
        return
    eval_entries = mapping_entries(root, "engineering_eval")
    if len(eval_entries) > 1:
        fail("duplicate engineering_eval blocks")
    if not eval_entries:
        return
    _eval_key, eval_node = eval_entries[0]
    reject_anchors_and_merges(eval_node, "engineering_eval")
    if not isinstance(eval_node, MappingNode):
        fail("engineering_eval must be a mapping block")
    validate_direct_mapping(eval_node, "engineering_eval")
    remote_entries = mapping_entries(eval_node, "remote")
    if len(remote_entries) > 1:
        fail("duplicate engineering_eval.remote keys")
    if not remote_entries:
        return
    _remote_key, remote_node = remote_entries[0]
    reject_anchors_and_merges(remote_node, "engineering_eval.remote")
    if not isinstance(remote_node, MappingNode):
        fail("engineering_eval.remote must be a mapping block")
    validate_direct_mapping(remote_node, "engineering_eval.remote")


validate_engineering_eval_structure(text, "engineering config")
validate_engineering_eval_structure(source_text, "engineering eval template")


def leading_indent(line: str) -> int:
    body = line.rstrip("\r\n")
    leading = body[: len(body) - len(body.lstrip(" \t"))]
    if "\t" in leading:
        fail("engineering eval config uses tab indentation")
    return len(leading)


def key_parts(line: str) -> tuple[int, str, str] | None:
    body = line.rstrip("\r\n")
    leading_indent(line)
    match = KEY_LINE.match(body)
    if match is None:
        return None
    return len(match.group("indent")), match.group("key"), match.group("trailing")


def block_key_lines(
    source_lines: list[str],
    key: str,
    indent: int,
    start: int = 0,
    end: int | None = None,
) -> list[int]:
    stop = len(source_lines) if end is None else end
    matches: list[int] = []
    for index in range(start, stop):
        parts = key_parts(source_lines[index])
        if parts is None:
            continue
        line_indent, line_key, trailing = parts
        if line_indent == indent and line_key == key:
            if not COMMENT_ONLY.fullmatch(trailing):
                fail(f"{key} must be a mapping block")
            matches.append(index)
    if len(matches) > 1:
        fail(f"duplicate {key} blocks")
    return matches

def block_bounds(source_lines: list[str], heading: str, indent: int) -> tuple[int, int] | None:
    key = heading[:-1]
    matches = block_key_lines(source_lines, key, indent)
    if not matches:
        return None
    start = matches[0]
    end = len(source_lines)
    for index in range(start + 1, len(source_lines)):
        line = source_lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        line_indent = leading_indent(line)
        if line_indent <= indent:
            end = index
            break
    return start, end


def top_level_block(value: str, heading: str) -> list[str]:
    source_lines = value.splitlines(keepends=True)
    bounds = block_bounds(source_lines, heading, 0)
    if bounds is None:
        return []
    return source_lines[bounds[0]:bounds[1]]


def direct_children(
    source_lines: list[str],
    start: int,
    end: int,
    indent: int,
) -> list[tuple[str, list[str]]]:
    expression = re.compile(rf"^ {{{indent}}}([A-Za-z_][A-Za-z0-9_]*):")
    starts: list[tuple[str, int]] = []
    seen: set[str] = set()
    for index in range(start + 1, end):
        line = source_lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if leading_indent(line) != indent:
            continue
        match = expression.match(line)
        if match is None:
            fail("engineering eval config structure is invalid")
        key = match.group(1)
        if key in seen:
            fail(f"duplicate engineering_eval.{key} keys")
        seen.add(key)
        starts.append((key, index))
    return [
        (
            key,
            source_lines[index : starts[position + 1][1] if position + 1 < len(starts) else end],
        )
        for position, (key, index) in enumerate(starts)
    ]


lines = text.splitlines(keepends=True)
bounds = block_bounds(lines, "engineering_eval:", 0)
start = bounds[0] if bounds is not None else None
if start is None:
    template_block = top_level_block(source_text, "engineering_eval:")
    if not template_block:
        print("error: engineering eval template block is unavailable", file=sys.stderr)
        raise SystemExit(1)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] = lines[-1] + "\n"
    if lines and lines[-1].strip():
        lines.append("\n")
    lines.extend(template_block)
    text_changed = True
else:
    text_changed = False

if start is not None:
    bounds = block_bounds(lines, "engineering_eval:", 0)
    template_lines = source_text.splitlines(keepends=True)
    template_bounds = block_bounds(template_lines, "engineering_eval:", 0)
    if bounds is None or template_bounds is None:
        print("error: engineering eval config structure is invalid", file=sys.stderr)
        raise SystemExit(1)
    installed_children = {
        key for key, _block in direct_children(lines, bounds[0], bounds[1], 2)
    }
    template_children = direct_children(
        template_lines,
        template_bounds[0],
        template_bounds[1],
        2,
    )
    missing = [block for key, block in template_children if key not in installed_children]
    if missing:
        insertion = [line for block in missing for line in block]
        lines[bounds[1]:bounds[1]] = insertion
        text_changed = True

    bounds = block_bounds(lines, "engineering_eval:", 0)
    template_bounds = block_bounds(template_lines, "engineering_eval:", 0)
    if bounds is None or template_bounds is None:
        raise SystemExit(1)
    remote_bounds = block_bounds(lines[bounds[0]:bounds[1]], "remote:", 2)
    template_remote_bounds = block_bounds(
        template_lines[template_bounds[0]:template_bounds[1]],
        "remote:",
        2,
    )
    if remote_bounds is not None and template_remote_bounds is not None:
        remote_start = bounds[0] + remote_bounds[0]
        remote_end = bounds[0] + remote_bounds[1]
        template_remote_start = template_bounds[0] + template_remote_bounds[0]
        template_remote_end = template_bounds[0] + template_remote_bounds[1]
        installed_remote = {
            key for key, _block in direct_children(lines, remote_start, remote_end, 4)
        }
        template_remote = direct_children(
            template_lines,
            template_remote_start,
            template_remote_end,
            4,
        )
        missing_remote = [
            block for key, block in template_remote if key not in installed_remote
        ]
        if missing_remote:
            insertion = [line for block in missing_remote for line in block]
            lines[remote_end:remote_end] = insertion
            text_changed = True
    elif block_key_lines(lines, "remote", 2, bounds[0] + 1, bounds[1]):
        print("error: engineering eval config structure is invalid", file=sys.stderr)
        raise SystemExit(1)
if not text_changed:
    raise SystemExit(0)
validate_engineering_eval_structure("".join(lines), "engineering config")
temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
try:
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, metadata.st_mode & 0o777)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.writelines(lines)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    os.chmod(path, metadata.st_mode & 0o777)
finally:
    temporary.unlink(missing_ok=True)
PY
}

validate_profile_control_plane_sources() {
  profile_kind=$1
  case "$profile_kind" in
    engineering)
      stage_skills="eng-pipeline eng-plan eng-build eng-review eng-security eng-eval"
      ;;
    engineering-ops)
      stage_skills="eng-deploy eng-monitor eng-incident"
      ;;
    *)
      echo "error: unsupported engineering profile kind" >&2
      return 1
      ;;
  esac

  for skill in $stage_skills
  do
    source="$templates_dir/$profile_kind/skills/$skill/SKILL.md"
    if [ ! -f "$source" ] || [ -L "$source" ]; then
      echo "error: trusted engineering skill source is unavailable" >&2
      return 1
    fi
  done

  if [ "$profile_kind" = "engineering" ]; then
    for source in \
      "$templates_dir/engineering/runtime/eng_review_workflow" \
      "$templates_dir/engineering/runtime/eng_eval" \
      "$templates_dir/engineering/skills/eng-review/workflows/engineering-review.js" \
      "$templates_dir/engineering/skills/eng-pipeline/references/operator-procedures.md" \
      "$templates_dir/engineering/skills/eng-review/references/checklist.md" \
      "$templates_dir/engineering/skills/eng-eval/references/checklist.md"
    do
      if [ ! -f "$source" ] || [ -L "$source" ]; then
        echo "error: trusted engineering control-plane source is unavailable" >&2
        return 1
      fi
    done
  fi
}

stage_profile_control_plane() {
  profile_kind=$1
  dest=$2
  staging=$3
  case "$profile_kind" in
    engineering)
      stage_skills="eng-pipeline eng-plan eng-build eng-review eng-security eng-eval"
      ;;
    engineering-ops)
      stage_skills="eng-deploy eng-monitor eng-incident"
      ;;
  esac

  mkdir -p "$staging/skills"
  for skill in $stage_skills
  do
    mkdir -p "$staging/skills/$skill"
    cp "$templates_dir/$profile_kind/skills/$skill/SKILL.md" "$staging/skills/$skill/SKILL.md"
  done
  if [ "$profile_kind" = "engineering" ]; then
    mkdir -p "$staging/runtime" "$staging/workflows" \
      "$staging/references/eng-pipeline" "$staging/references/eng-review" \
      "$staging/references/eng-eval"
    cp "$templates_dir/engineering/runtime/eng_review_workflow" "$staging/runtime/eng_review_workflow"
    cp "$templates_dir/engineering/runtime/eng_eval" "$staging/runtime/eng_eval"
    cp "$templates_dir/engineering/skills/eng-review/workflows/engineering-review.js" "$staging/workflows/engineering-review.js"
    cp "$templates_dir/engineering/skills/eng-pipeline/references/operator-procedures.md" "$staging/references/eng-pipeline/operator-procedures.md"
    cp "$templates_dir/engineering/skills/eng-review/references/checklist.md" "$staging/references/eng-review/checklist.md"
    cp "$templates_dir/engineering/skills/eng-eval/references/checklist.md" "$staging/references/eng-eval/checklist.md"
    printf '%s\n' "$repo_root" > "$staging/runtime/operator-root"
    chmod 755 "$staging/runtime/eng_review_workflow" "$staging/runtime/eng_eval"
    chmod 600 "$staging/runtime/operator-root"
    write_engineering_review_metadata "$staging/runtime"
    if [ -f "$dest/config.yaml" ]; then
      cp -p "$dest/config.yaml" "$staging/config.yaml"
      migrate_engineering_eval_config "$staging/config.yaml" "$templates_dir/engineering/config.yaml"
    fi
  fi
}

preflight_repo_venv || exit 1

if [ "$refresh_engineering" -eq 1 ]; then
  validate_profile_control_plane_sources engineering
  validate_profile_control_plane_sources engineering-ops
  preflight_engineering_control_plane_target "$target/engineering" engineering
  preflight_engineering_control_plane_target "$target/engineering-ops" engineering-ops

  # Hold one trusted-parent lock from before staging until after cleanup. The
  # inherited descriptor is also validated by engineering_publish.py, so direct
  # publisher calls and the real wrapper share the same serialization boundary.
  if [ -z "${OC_ENGINEERING_REFRESH_LOCK_FD:-}" ]; then
    exec "$repo_python" -I - "$target" "$0" <<'PY'
import fcntl
import os
import stat
import sys

parent, script = sys.argv[1:]
parent_fd = os.open(
    parent,
    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
)
try:
    parent_stat = os.fstat(parent_fd)
    if (
        not stat.S_ISDIR(parent_stat.st_mode)
        or parent_stat.st_uid not in {0, os.geteuid()}
        or parent_stat.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise OSError("unsafe profiles parent")
    fd = os.open(
        ".engineering-publish.lock",
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=parent_fd,
    )
    linked = os.lstat(".engineering-publish.lock", dir_fd=parent_fd)
    opened = os.fstat(fd)
    if (
        not stat.S_ISREG(linked.st_mode)
        or linked.st_nlink != 1
        or (linked.st_dev, linked.st_ino) != (opened.st_dev, opened.st_ino)
        or linked.st_uid not in {0, os.geteuid()}
        or stat.S_IMODE(linked.st_mode) != 0o600
    ):
        raise OSError("unsafe refresh lock")
    fcntl.flock(fd, fcntl.LOCK_EX)
    inherited_fd = fcntl.fcntl(fd, fcntl.F_DUPFD, 200)
    os.close(fd)
    fd = inherited_fd
    os.set_inheritable(fd, True)
finally:
    os.close(parent_fd)
environment = dict(os.environ)
environment["OC_ENGINEERING_REFRESH_LOCK_FD"] = str(fd)
os.execve(
    "/bin/sh",
    ["/bin/sh", script, "--refresh-engineering-control-plane", parent],
    environment,
)
PY
  else
    "$repo_python" -I - "$target" "$OC_ENGINEERING_REFRESH_LOCK_FD" <<'PY'
import fcntl
import os
import stat
import sys

parent, raw_fd = sys.argv[1:]
fd = int(raw_fd)
parent_fd = os.open(
    parent,
    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
)
try:
    linked = os.lstat(".engineering-publish.lock", dir_fd=parent_fd)
    opened = os.fstat(fd)
    if (
        not stat.S_ISREG(linked.st_mode)
        or linked.st_nlink != 1
        or (linked.st_dev, linked.st_ino) != (opened.st_dev, opened.st_ino)
        or linked.st_uid not in {0, os.geteuid()}
        or stat.S_IMODE(linked.st_mode) != 0o600
    ):
        raise OSError("unsafe inherited refresh lock")
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
finally:
    os.close(parent_fd)
PY
  fi

  engineering_staging="$target/engineering/.engineering-control-plane.staging"
  operations_staging="$target/engineering-ops/.engineering-control-plane.staging"
  transaction_journal="$target/.engineering-publish.transaction.json"
  cleanup_engineering_staging() {
    if [ -e "$transaction_journal" ] || [ -L "$transaction_journal" ]; then
      return
    fi
    rm -rf "$engineering_staging" "$operations_staging"
  }
  trap cleanup_engineering_staging 0 1 2 3 15
  if [ -e "$transaction_journal" ] || [ -L "$transaction_journal" ]; then
    if [ ! -d "$engineering_staging" ] || [ -L "$engineering_staging" ] \
       || [ ! -d "$operations_staging" ] || [ -L "$operations_staging" ]; then
      echo "error: durable engineering refresh staging is missing or unsafe" >&2
      exit 1
    fi
  else
    rm -rf "$engineering_staging" "$operations_staging"
    mkdir -m 700 "$engineering_staging" "$operations_staging"
    stage_profile_control_plane engineering "$target/engineering" "$engineering_staging"
    stage_profile_control_plane engineering-ops "$target/engineering-ops" "$operations_staging"
  fi

  config_flag=
  if [ -f "$engineering_staging/config.yaml" ]; then
    config_flag=--with-config
  fi

  # Publish both profiles under one coordinator. Both staging trees and both
  # destinations are pinned and validated before the first leaf is replaced;
  # rollback state is retained for both profiles until both publications pass.
  "$repo_python" "$repo_root/scripts/engineering_publish.py" \
    "$target/engineering" "$engineering_staging" \
    --profile-kind engineering $config_flag \
    --paired-ops-dest "$target/engineering-ops" \
    --paired-ops-staging "$operations_staging"

  trap - 0 1 2 3 15
  rm -rf "$engineering_staging" "$operations_staging"
  echo "refreshed engineering and engineering-ops control planes"
  exit 0
fi

mkdir -p "$target"

installed=0
skipped=0

# Iterate every immediate child dir of profile_templates. Using a glob keeps
# this POSIX/bash-3.2 friendly (no `find -print0`, no mapfile).
for template in "$templates_dir"/*/; do
  # If the glob matched nothing literally, skip the unexpanded pattern.
  [ -d "$template" ] || continue

  # Strip the trailing slash, then take the basename as the profile name.
  template="${template%/}"
  name=$(basename "$template")
  dest="$target/$name"

  if [ -f "$dest/SOUL.md" ]; then
    echo "skip $name (exists)"
    skipped=$((skipped + 1))
    continue
  fi

  # Fresh install: recursive copy of the whole template tree. `cp -R src/.`
  # copies the contents into an existing dest dir without nesting.
  mkdir -p "$dest"
  cp -R "$template/." "$dest/"

  # Engineering control-plane launchers resolve only the operator-installed
  # checkout, never a candidate worktree. The root file is generated here so it
  # cannot be supplied by repository content under review.
  if [ "$name" = "engineering" ] && [ -d "$dest/runtime" ]; then
    printf '%s\n' "$repo_root" > "$dest/runtime/operator-root"
    chmod 600 "$dest/runtime/operator-root"
    chmod 755 "$dest/runtime/eng_review_workflow" "$dest/runtime/eng_eval"
    seed_engineering_review_metadata "$dest/runtime"
  fi

  # Substitute the <REPO> placeholder (templates that point
  # skills.external_dirs at vendored packs, e.g. the security profile) with the
  # absolute repo root, so a fresh install resolves the packs instead of leaving
  # a literal "<REPO>/vendor/..." path that never exists.
  if [ -f "$dest/config.yaml" ] && grep -q '<REPO>' "$dest/config.yaml" 2>/dev/null; then
    sed "s#<REPO>#${repo_root}#g" "$dest/config.yaml" > "$dest/config.yaml.tmp" \
      && mv "$dest/config.yaml.tmp" "$dest/config.yaml"
    echo "  resolved <REPO> -> $repo_root in $name/config.yaml"
  fi
  echo "installed $name"
  installed=$((installed + 1))
done

echo "summary: installed $installed, skipped $skipped"
exit 0
