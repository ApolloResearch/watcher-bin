#!/usr/bin/env bash
# Test the installed processor wheel with the pinned agentgateway release binary, outside the checkout.
#
# The binary is downloaded and checked against its published SHA-256 before the
# tests start; the tests then run with loopback-only networking. The live tests
# need a Watcher server and are not part of this recipe.
set -euo pipefail
example_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
run_parent="${WATCHER_EXAMPLE_RUN_DIR:-${TMPDIR:-/tmp}}"
mkdir -p "$run_parent"
run_dir="$(mktemp -d "$run_parent/watcher-agentgateway-native.XXXXXX")"
mkdir -p "$run_dir/dist" "$run_dir/installed/reports"
printf 'Installed-artifact test directory: %s\n' "$run_dir"
sdk_wheel="${WATCHER_SDK_WHEEL:-}"
if [[ -z "$sdk_wheel" ]]; then
  uv build "$example_dir/../.." --wheel --out-dir "$run_dir/dist"
  sdk_wheels=("$run_dir"/dist/watcher_sdk-*.whl)
  test "${#sdk_wheels[@]}" -eq 1
  sdk_wheel="${sdk_wheels[0]}"
fi
test -f "$sdk_wheel"
uv build --no-sources "$example_dir" --wheel --out-dir "$run_dir/dist"
uv export --project "$example_dir" --frozen --no-emit-project \
  --no-emit-package watcher-sdk --format requirements-txt --output-file "$run_dir/requirements.txt" > "$run_dir/export.log"
uv venv --python 3.12 "$run_dir/venv"
uv pip install --python "$run_dir/venv/bin/python" --require-hashes --no-deps -r "$run_dir/requirements.txt"
uv pip install --python "$run_dir/venv/bin/python" --no-deps "$sdk_wheel" "$run_dir"/dist/watcher_agentgateway_example-*.whl
uv pip check --python "$run_dir/venv/bin/python"
binary="$(bash "$example_dir/tests/native/fetch-agentgateway.sh" "$run_dir/agentgateway")"
cp -R "$example_dir/tests" "$run_dir/installed/tests"
cp -R "$example_dir/demo" "$run_dir/installed/demo"
cp -R "$example_dir/gateway" "$run_dir/installed/gateway"
cp "$example_dir/pyproject.toml" "$run_dir/installed/pyproject.toml"
cd "$run_dir/installed"
env -i PATH="$PATH" TERM=dumb "$example_dir/../run-without-network.sh" \
  env AGENTGATEWAY_BIN="$binary" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONDONTWRITEBYTECODE=1 \
  "$run_dir/venv/bin/python" -m pytest -p pytest_asyncio.plugin -c pyproject.toml tests \
  --ignore tests/native/test_live_api.py --ignore tests/native/test_live_withheld.py \
  --junitxml=reports/native.xml
"$run_dir/venv/bin/python" - "$run_dir" "$sdk_wheel" "$binary" <<'PY'
import hashlib, importlib.metadata, json, platform, subprocess, sys
from pathlib import Path

root, sdk, binary = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
version = json.loads(subprocess.check_output([str(binary), "--version"], text=True))
receipt = {
    "slug": "agentgateway",
    "python": platform.python_version(),
    "watcher_sdk": importlib.metadata.version("watcher-sdk"),
    "sdk_wheel_sha256": hashlib.sha256(sdk.read_bytes()).hexdigest(),
    "agentgateway": version,
    "agentgateway_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
    "python_distributions": {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()},
    "artifact_hashes": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in (root / "dist").glob("*.whl")},
}
(root / "installed/reports/installed-versions.json").write_text(json.dumps(receipt, indent=2) + "\n")
environment = {
    "platform": platform.platform(),
    "runtimes": {"python": platform.python_version()},
    "upstream_versions": {"agentgateway": version["version"]},
    "watcher_sdk": {"version": receipt["watcher_sdk"], "revision": None, "artifact_sha256": receipt["sdk_wheel_sha256"]},
}
(root / "installed/reports/environment.json").write_text(json.dumps(environment, indent=2) + "\n")
PY
printf 'Retained artifact test reports: %s\n' "$run_dir/installed/reports"
