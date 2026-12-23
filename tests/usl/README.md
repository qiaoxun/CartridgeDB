# Manual USL dbt-Doris connection check

`run_dbt_debug.py` checks whether the **unchanged** `dbt-doris` adapter in the local USL DW image can connect to SQLiteAnything's Doris-compatible endpoint. It runs dbt's `debug --target doris` command only. A pass verifies the dbt project/profile checks and the adapter connection check; it does not run USL models, validate query compatibility, or claim distributed Doris behavior.

## Run

From the SQLiteAnything repository root:

```sh
python tests/usl/run_dbt_debug.py
```

Options:

```sh
python tests/usl/run_dbt_debug.py \
  --usl-root /Users/joeyqiao/bot/projects/universal-semantic-layer \
  --image universal-semantic-layer-dw-api:latest \
  --port 19030
```

By default, the script uses that USL checkout, the existing `universal-semantic-layer-dw-api:latest` image, and a randomly selected free local TCP port. Docker and the image must already be available. The container must resolve `host.docker.internal` to the host running SQLiteAnything.

## What it does

1. Writes a temporary Doris-only SQLiteAnything config with `bind: 0.0.0.0`, a generated root password, temporary data, and a temporary process log. It starts `python main.py serve` from this repository.
2. Waits for the selected Doris port and creates `salesforce_bronze` through SQLiteAnything's existing raw MySQL test client. No separate database client is installed or invoked.
3. Runs the selected image with `docker run --rm --network bridge`, mounts `${USL_ROOT}/dw/dbt_project` at `/usl/dbt_project` **read-only**, and invokes `dbt debug --target doris`. The project/profile locations point to that mount. dbt's target and logs go under `/tmp` inside the disposable container. The connection uses `host.docker.internal`, the selected port, and the generated credentials.
4. Stops the SQLiteAnything process and removes only the harness's temporary files. Docker removes the one-shot container. It does not edit the USL checkout or repository files.

The run passes only when `profiles.yml file [OK found and valid]`, `dbt_project.yml file [OK found and valid]`, and `Connection test: [OK connection ok]` appear without another failed check. If dbt's only failed check is the git dependency check and its diagnostic says Git is unavailable, the script reports an environment warning and succeeds for connection compatibility. Any Doris connection failure or other failed dbt check fails the run.

## Limits and network safety

This is a manual, local compatibility check, not a production service or a complete USL integration suite. DorisCompat is non-TLS, and the required `0.0.0.0` bind lets the Docker bridge reach the host service. The selected port is temporary, but the host listener may be reachable on other host interfaces while the check runs. Run it only on a trusted local machine/network, do not expose or forward that port outside local testing, and do not use real credentials or data. The harness does not ask Docker to publish a container port; it connects from the container to the temporary host listener.
