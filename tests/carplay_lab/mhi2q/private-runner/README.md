# Private lab runner

The lab needs the stock firmware, which must not reach a public repository or its CI. This setup runs the lab on a machine you control and publishes one commit status, plus a filtered summary.

## How it works

1. A **private** repository holds [lab.yml](lab.yml) and has a self-hosted runner labelled `mhi2q-lab`. The firmware stays on that machine, outside the repository.
2. Every night, or on request, the `lab` job checks out the public branch, builds the release, and runs `install-e2e`, `power-cuts` and `rescue-e2e` for each profile.
3. The `publish` job runs on a GitHub machine. It passes each `result.json` through [publish.py](../publish.py), then sets the `head-unit-lab` status on the public commit.

## What stays private

`publish.py` copies only the fields it knows, and only when each value matches its own pattern: mode, train, pass or fail, seed, hashes, counts and fixed step names. Logs, screenshots, disk images and error texts are never copied. Dropped fields are counted in `private_fields`.

The raw `result.json` files, which can quote firmware file names, stay for 7 days as artifacts of the private repository. No firmware file is uploaded anywhere.

## Rules

- **Never attach the runner to the public repository.** Anyone who opens a pull request could then run code on the machine that has the firmware.
- **Only merged commits run.** The workflow refuses a hash that is not on the public branch. A pull request is tested after review and merge, not before.
- **The filter comes from a reviewed copy.** `source` is a submodule of the private repository, moved by hand. A commit under test cannot change what is published.
- **The lab job has no secret.** The token exists only in the `publish` job.
- Use a dedicated machine or VM and an ordinary user. The runner still executes merged code next to the firmware, so limit its outbound network where you can.

## Set up

1. Prepare the kits on the machine as the runner's user: `lab.sh pin`, `prepare` and `disk-prepare`, as described in the [lab README](../README.md). Install the release build tools too.
2. Create the private repository and add this project as the submodule `source`. Copy `lab.yml` to `.github/workflows/`.
3. Register the machine as a self-hosted runner of that private repository, with the label `mhi2q-lab`.
4. Set two repository variables: `LAB_PROFILES` (for example `mu1316 mu1329-p5092`) and `MIB_CARD` (path of an unzipped M.I.B. card on the machine).
5. Create the environment `public-results` with the secret `PUBLIC_STATUS_TOKEN`: a fine-grained token limited to the public repository, with only "Commit statuses: write".

This workflow has not been run yet. It needs a machine with the firmware.
