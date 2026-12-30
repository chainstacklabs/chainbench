<img width="1200" alt="Labs" src="https://user-images.githubusercontent.com/99700157/213291931-5a822628-5b8a-4768-980d-65f324985d32.png">

<p>
 <h3 align="center">Chainstack is the leading suite of services connecting developers with Web3 infrastructure</h3>
</p>

<p align="center">
  <a target="_blank" href="https://chainstack.com/build-better-with-ethereum/?utm_source=github&utm_medium=referral&utm_campaign=chainbench"><img src="https://raw.githubusercontent.com/soos3d/blockchain-badges/main/protocols_badges/Ethereum.svg" /></a>&nbsp;  
  <a target="_blank" href="https://chainstack.com/build-better-with-bnb-smart-chain/?utm_source=github&utm_medium=referral&utm_campaign=chainbench"><img src="https://raw.githubusercontent.com/soos3d/blockchain-badges/main/protocols_badges/BNB.svg" /></a>&nbsp;
  <a target="_blank" href="https://chainstack.com/build-better-with-polygon/?utm_source=github&utm_medium=referral&utm_campaign=chainbench"><img src="https://raw.githubusercontent.com/soos3d/blockchain-badges/main/protocols_badges/Polygon.svg" /></a>&nbsp;
  <a target="_blank" href="https://chainstack.com/build-better-with-avalanche/?utm_source=github&utm_medium=referral&utm_campaign=chainbench"><img src="https://raw.githubusercontent.com/soos3d/blockchain-badges/main/protocols_badges/Avalanche.svg" /></a>&nbsp;
  <a target="_blank" href="https://chainstack.com/build-better-with-solana/?utm_source=github&utm_medium=referral&utm_campaign=chainbench"><img src="https://raw.githubusercontent.com/soos3d/blockchain-badges/main/protocols_badges/Solana.svg" /></a>&nbsp;
<a target="_blank" href="https://chainstack.com/build-better-with-starknet/?utm_source=github&utm_medium=referral&utm_campaign=chainbench"><img src="https://raw.githubusercontent.com/soos3d/blockchain-badges/main/protocols_badges/Starknet.svg" /></a>&nbsp;
</p>

<p align="center">
  • <a target="_blank" href="https://chainstack.com/?utm_source=github&utm_medium=referral&utm_campaign=chainbench">Homepage</a> •
  <a target="_blank" href="https://chainstack.com/protocols/?utm_source=github&utm_medium=referral&utm_campaign=chainbench">Supported protocols</a> •
  <a target="_blank" href="https://chainstack.com/blog/?utm_source=github&utm_medium=referral&utm_campaign=chainbench">Chainstack blog</a> •
  <a target="_blank" href="https://docs.chainstack.com/docs/platform-introduction?utm_source=github&utm_medium=referral&utm_campaign=chainbench">Chainstack docs</a> •
  <a target="_blank" href="https://docs.chainstack.com/reference/blockchain-apis?utm_source=github&utm_medium=referral&utm_campaign=chainbench">Blockchain API reference</a> • <br> 
  • <a target="_blank" href="https://console.chainstack.com/sign-up?utm_source=github&utm_medium=referral&utm_campaign=chainbench">Start for free</a> •
</p>

# Chainbench
![checks status](https://github.com/chainstacklabs/chainbench/actions/workflows/checks.yml/badge.svg) 
![build status](https://github.com/chainstacklabs/chainbench/actions/workflows/python-publish.yml/badge.svg)
![version](https://img.shields.io/pypi/v/chainbench)
![license](https://img.shields.io/github/license/chainstacklabs/chainbench)

This project allows you to benchmark your blockchain infrastructure. It uses [Locust](https://docs.locust.io/en/stable/index.html) under the hood.

## Project Details

Chainbench allows easy profile definition for any EVM-compatible blockchain and Solana, including partial support for Starknet. You can use both hard-coded values and real chain data for dynamic call parameters.

Main features:
- Built-in profiles for Ethereum, Binance Smart Chain, Polygon, Solana, Base, Arbitrum, Avalanche, Fantom, Gnosis, Oasis, Optimism, Ronin and Starknet, as well as some generic EVM-based profiles
- Support for custom profiles
- Dynamic call params generation using real chain data
- Headless and web UI modes

Check out the [docs](docs/PROFILE.md) for more information about the profile creation.

## Prerequisites

- Python 3.10+
- Poetry 1.7+ (installation instructions [here](https://python-poetry.org/docs/#installation))

## Installation

### Using pip

```shell
pip install chainbench
```

After installation, you can run the tool using the following command:
```shell
chainbench start --help
```

### Using Poetry

Clone the repository:
```shell
git clone git@github.com:chainstacklabs/chainbench.git
```

Install dependencies:
```shell
cd chainbench && poetry install --without dev
```

When installing using Poetry, you can run the tool using the following command:
```shell
poetry run chainbench
```

## Example Usage
All the examples below assume that you have installed the tool using `pip`. If you installed it using `poetry`, replace `chainbench` with `poetry run chainbench`.

To list all available commands and options, run:
```shell
chainbench --help
```
`start` command is used to start a load test. To learn about the parameters and flags, run the following command:
```shell
chainbench start --help
```

You may specify a method to test, for example:
```shell
chainbench start eth_blockNumber --users 50 --workers 2 --test-time 12h --target https://node-url --headless --autoquit 
```
This will run a load test with `eth_blockNumber` method calls with 2 workers, 50 users and 12 hours test time in headless mode with default test data size S.
After the test is finished, the tool will automatically quit.
If you run the command above without '--headless' flag, it will start a web UI where you may select other methods to run tests with.

To see which methods are supported, run:
```shell
chainbench list methods
```

You may also specify a profile with multiple methods and weights to use for the test instead of testing a single method. For example:
```shell
chainbench start --profile bsc.general --users 50 --workers 2 --test-time 12h --target https://node-url --headless --autoquit
```
This will run a load test with a general BSC profile.


### Parameters and Flags
- `-p`, `--profile`: Specifies the profile to use for the benchmark. Available profiles can be found in the profile directory. Sample usage `-p bsc.general`
- `-d`, `--profile-dir`: Specifies the base directory to use which contain profiles, supporting up to one-level of subdirectories.
- `--profile-path`: Specifies the full path to the profile file to use for the benchmark. Overrides `--profile` and `--profile-dir` options.
- `-s`, `--shape`: Specifies the shape of the load pattern. List available shapes with `chainbench list shapes`.
- `-u`, `--users`: Sets the number of simulated users to use for the benchmark.
- `-r`, `--spawn-rate`: Sets the spawn rate of users per second.
- `-w`, `--workers`: Sets the number of worker threads to use for the benchmark.
- `-t`, `--test-time`: Sets the duration of the test to run.
- `--target`: Specifies the target blockchain node URL that the benchmark will connect to.
- `--headless`: Runs the benchmark in headless mode, meaning that no graphical user interface (GUI) will be displayed during the test. This is useful for running the test on a remote server or when the GUI is not needed.
- `--autoquit`: Tells the Chainbench tool to automatically quit after the test has finished. This is useful for running the benchmark in an automated environment where manual intervention is not desired.
- `--help`: Displays the help message.
- `--debug-trace-methods`: Enables tasks tagged with debug or trace to be executed
- `-E`, `--exclude-tags`: Exclude tasks tagged with custom tags from the test. You may specify this option multiple times, or give a comma-separated list, e.g. `-E custom-tag,other-tag`.
- `--use-latest-blocks`: Use latest blocks for test data generation and runs a background process to update the test data with latest blocks.
- `--size`: Specifies the test data size. Available values are XS, S, M, L, XL. Default is S.
- `--batch`: Runs the test using batch requests. This will send multiple requests in a single batch request. The number of requests in a batch can be specified using the `--batch-size` flag. Default batch size is 10.
- `--ref-url`: Specifies the reference blockchain node URL that will be used to fetch test data from before the benchmark starts.
- `--start-block`: Starting block number to use when generating test data. Must be used together with `--end-block`.
- `--end-block`: Ending block number to use when generating test data. Must be greater than `--start-block`. Note: if `--use-latest-blocks` is set, this custom range is ignored.
- `--seed`: Seed for randomly selecting test data and request parameters. Defaults to 42, so runs over the same block range pick the same test data and parameters unless you set a different seed.
- `--save-test-data`: Saves the test data used by the run to a file so it can be reused later with `--test-data-file`.
- `--test-data-file`: Loads test data from a file saved with `--save-test-data` instead of fetching it from the node.
- `--max-fail-ratio`, `--max-p95`, `--max-p99`, `--min-rps`: Pass/fail thresholds for the run. See [Thresholds and Exit Codes](#thresholds-and-exit-codes).

You may also run `chainbench start --help` for the full list of parameters and flags.

### Config File
Instead of passing every option on the command line, you can put them in a TOML file and pass it with `--config` (or `-c`):
```toml
[start]
profile = "evm.light"
target = "https://node-url"
users = 50
workers = 2
test-time = "10m"
headless = true
autoquit = true
exclude-tags = ["custom-tag"]
```
```shell
chainbench start --config chainbench.toml
chainbench start --config chainbench.toml --users 100   # command line options override the file
```
Each table is named after a command (`[start]`, `[discover]`), and keys are the command's long option names. Relative paths
are resolved against the config file's directory. See [chainbench.example.toml](chainbench.example.toml) for an example.

- Anything given on the command line wins over the file. That includes choosing what to run: a method, `--profile-path` or `--profile` on the command line replaces whichever of `method`, `profile-path` and `profile` the file sets, e.g. `chainbench start -c chainbench.toml eth_blockNumber` runs the method even if the file sets `profile`.
- `profile-dir` from the file still applies to a `--profile` given on the command line, and a `-d` given on the command line is where the file's `profile` is looked up. A `-d` on the command line also replaces a `method` or `profile-path` from the file, so it runs the file's `profile` from that directory, or the whole directory.
- When the command line gives two options that compete, the one that is not used is reported, e.g. `--profile-path` with a method.
- To clear a value the file sets, pass an empty string, e.g. `--profile ""` (with `-d` this runs every profile in the directory), `--shape ""`, `--start-block "" --end-block ""`, `-m ""`, `--test-data-file ""` or `-E ""`. An empty string in the file also leaves the option unset.
- To turn off a flag the file turns on, use its `--no-` form, e.g. `--no-headless` or `--no-use-latest-blocks`.
- Options that take a comma-separated list are written as one string, e.g. `clients = "geth,erigon"`. Options you can repeat on the command line, like `exclude-tags`, take a TOML list or a comma-separated string.
- Numbers are accepted for text options and used as text, e.g. `test-time = 60` is the same as `--test-time 60` (60 seconds).
- The whole file is checked, so a mistake in `[discover]` is reported when running `start` too. Each option can appear once per table (`test-time` and `test_time` are the same option), and `--config` can only be given once.

### Profiles
Default profiles are located in the [`profile`](chainbench/profile) directory. For a tutorial on how to create custom profiles, please refer to [this document](docs/PROFILE.md).

You may use the following command to list all profiles available out of the box:
```shell
chainbench list profiles
```

The `-d` or `--profile-dir` flag can be used to specify a custom directory with profiles. For example:
```shell
chainbench start --profile-dir /path/to/profiles --profile my-profile --users 50 --workers 2 --test-time 12h --target https://node-url --headless --autoquit
```
This will run a load test using `/path/to/profiles/my-profile.py` profile.

It's possible to group profiles into directories. For example, you can create a directory called `bsc` and put all the BSC profiles there. Then you can run a load test using the following command:
```shell
chainbench start --profile-dir /path/to/profiles --profile bsc.my-profile --users 50 --workers 2 --test-time 12h --target https://node-url --headless --autoquit
```

Chainbench will look for the profile in `/path/to/profiles/bsc/my-profile.py`. Currently, only one level of nesting is supported.

There are built-in `evm.light` and `evm.heavy` profiles for EVM-compatible chains.

Here's an example of how to run a load test for Ethereum using the `evm.light` profile:
```shell
chainbench start --profile evm.light --users 50 --workers 2 --test-time 12h --target https://node-url --headless --autoquit
```

## Load Pattern Shapes
Load pattern shapes are used to define how the load will be distributed over time. You may specify the shape of the load pattern using the `-s` or `--shape` flag.
This is an optional flag and if not specified, the default shape will be used. The default shape is `ramp-up` which means the load will increase linearly over time at
the spawn-rate until the specified number of users is reached, after that it will maintain the number of users until test duration is over.

Other available shapes are:
- `step` - The load will increase in steps. `--spawn-rate` flag is required to specify the step size. The number of steps will be calculated based on `--users` divided by `--spawn-rate`. The duration of each step will be calculated based on `--test-time` divided by the number of steps.
- `spike` - The load will run in a spike pattern. The load will ramp up to 10% of the total users for 40% of the test duration and then spike to 100% of the total users as specified by `--users` for 20% of test duration and then reduce back to 10% of total users until the test duration is over.

Use the following command to list all shapes in chainbench/shapes
```shell
chainbench list shapes
```
You may add your own custom shapes by copying one of the existing shapes in chainbench/shapes and modifying them to fit your requirements.


### Test Data Size
You may specify the test data size using the `--size` flag. This will determine how much data is used in the test.
Take note that larger data size will result in longer test data generation time before the test starts.
We plan to add an option to reuse previously generated test data in the future to avoid regenerating the same
test data for multiple test runs.

| Size  | Blocks  |
|-------|---------|
| XS    | 10      |
| S     | 100     |
| M     | 1,000   |
| L     | 10,000  |
| XL    | 100,000 |


### Test Data - Using Latest Blocks
When running tests on nodes that are running in sync modes that do not have access to the full blockchain history, it is recommended to use the `--use-latest-blocks` flag.

Example:
If the node runs in a sync mode that only keeps the last 128 blocks in history, you may run a test with the following command:
```shell
chainbench start --profile evm.light --users 50 --workers 2 --test-time 1h --target https://node-url --headless --autoquit --use-latest-blocks --size S
```

With test data size S and `--use-latest-blocks` flag, the tool will generate test data using the latest 100 blocks.
Chainbench will keep the test data up to date by running a background process that will update the test data with latest blocks.

### Random Seed
Every simulated user picks its request parameters (accounts, transactions, blocks, block ranges) and its next task from
its own random number generator. Each generator is seeded from the run seed, the worker's position in the order Locust
hands out users, and the order in which the user was spawned, so different users and workers send different parameters
instead of repeating each other's requests.

The run seed defaults to 42 and is printed at the start of every run. Two runs with the same profile, seed, number of
users and number of workers, over the same block range, select the same test data blocks and give each user the same
sequence of tasks and parameters, which keeps results comparable, for example when benchmarking two nodes. Use `--seed`
with another number to vary them:
```shell
chainbench start --profile evm.light --users 50 --workers 2 --target https://node-url --headless --autoquit --seed 7
```
The seed reproduces the random choices, not the blockchain data they are made from. Things that still change the
selection between runs:
- By default, test data blocks are chosen from a range that ends at the chain head, so a chain that has advanced gives
  different blocks. To keep the blocks fixed, save the test data once and load it in later runs (see
  [Test Data Files](#test-data-files)), or on EVM chains pin the range with `--start-block` and `--end-block`. On Solana
  the range also starts at the node's oldest available block. With `--use-latest-blocks`, the test data follows the
  chain head.
- When fetching a block fails, it is retried with a newly drawn block, so a run with fetch errors can end up with
  different blocks.
- How many requests each user sends depends on test duration and response times: longer runs, or runs against a faster
  node, send more of each sequence.
- Load shapes that remove users during the test, such as spikes, don't replay exactly: which users Locust stops is not
  repeatable.
- The worker that serves a replayed user can differ between runs. Users are handed out in the order Locust sorts
  workers by id, and worker ids contain a random part, so the same users may show up in a different `worker_N.log` file.
- Task choice is seeded for Locust's standard task sets. Custom profiles using `MarkovTaskSet` still pick their next
  task with Python's global random module.
- JSON-RPC request ids are still random, so raw request bodies differ between runs even when the parameters match.

### Test Data Files
Fetching test data can take a while for larger sizes, and the blocks a run picks depend on the chain head at the time it
starts. To reuse exactly the same test data across runs, save it once and load it in later runs:
```shell
chainbench start --profile evm.light --target https://node-url --size M --save-test-data test-data/ethereum-m.json --headless --autoquit
chainbench start --profile evm.heavy --target https://other-node-url --test-data-file test-data/ethereum-m.json --headless --autoquit
```
A test data file can be used with any profile of the same chain type (for example, any EVM profile). For EVM chains, the
target's chain id must match the chain id the file was saved from. Files for other chains, such as Solana or the Ethereum
beacon chain, are not checked against the target's network, so make sure you load a file saved from the same network.
`--test-data-file` cannot be combined with `--use-latest-blocks`, and `--size`, `--start-block`, `--end-block` and
`--ref-url` are ignored when it is set.
The run prints when the data in the file was fetched; saving a loaded file again keeps that time. Nodes that keep only
recent history (such as most Solana RPC nodes) may no longer serve the blocks in an older file.

Test data files store every block with its full list of transactions, so they grow quickly with the size. As a rough
guide for Ethereum mainnet, a block takes 100–200 KB, which makes an M file 100–200 MB and an L file 1–2 GB. Loading a
file takes about five times its size in memory on the master, which reads it. Workers receive the blocks from the master
and only hold the blocks themselves.

### Thresholds and Exit Codes
By default `chainbench start` exits with code 0 however the run went. To let a CI job or scheduler tell a good run from a
bad one, set one or more thresholds. They are checked against all requests of the run when it ends:

| Option | The run fails if | Example |
| ------ | ---------------- | ------- |
| `--max-fail-ratio` | the share of failed requests is above this | `0.01` or `1%` |
| `--max-p95` | the 95th percentile response time is above this | `500ms`, `2s` (a plain number is milliseconds) |
| `--max-p99` | the 99th percentile response time is above this | `2s` |
| `--min-rps` | the average requests per second over the run is below this | `100` |

```shell
chainbench start --profile evm.light --users 50 --workers 2 --test-time 5m --target https://node-url --headless --autoquit \
  --max-fail-ratio 1% --max-p95 500ms --min-rps 100
```

Each threshold prints a line at the end of the run, which is also written to `report.log`:
```
CHECK PASSED: fail ratio was 0.12% (threshold: at most 1.00%)
CHECK FAILED: p95 was 640 ms (threshold: at most 500 ms)
CHECK PASSED: requests per second was 132.40 (threshold: at least 100.00)
```

A threshold also fails if the run made no requests. Thresholds can be set in the [config file](#config-file) too, e.g.
`max-p95 = "500ms"`. Their results are also recorded in the run's [summary](#run-summary).

Exit codes of `chainbench start`:
- `0`: the run finished, and met every threshold that was set. Failed requests alone don't change the exit code.
- `3`: the test data could not be prepared, so the run didn't start.
- `4`: the run missed one or more thresholds.

### Run Summary
Each run writes `summary.json` to its results directory, next to Locust's reports. It records what was run and how it
went in one file, for CI checks, dashboards and comparing runs. It is written when the run ends, including runs that miss
a threshold, but not when the test data could not be prepared (exit code 3), because the run did not start.

```json
{
  "schema": 1,
  "chainbench_version": "0.9.0",
  "run": {
    "profile": "evm.light", "method": null, "shape": null,
    "users": 50, "spawn_rate": 10.0, "workers": 2, "test_time_s": 600, "seed": 42, "batch": false, "batch_size": 10,
    "started_at": "2026-12-30T10:00:01+00:00", "stopped_at": "2026-12-30T10:10:01+00:00", "duration_s": 600.0
  },
  "target": {"host": "node.example.com", "client_version": "Geth/v1.14.0-stable/linux-amd64/go1.22.2", "chain_id": 1},
  "test_data": {
    "source": "fetched", "size": "S", "block_range": {"start": 21000000, "end": 21000099}, "reference_host": null
  },
  "stats": {
    "total": {
      "requests": 120000, "failures": 240, "fail_ratio": 0.002, "rps": 200.0,
      "avg_ms": 85.2, "min_ms": 12.1, "max_ms": 2400.0, "p50_ms": 60, "p90_ms": 150, "p95_ms": 210, "p99_ms": 640
    },
    "requests": [
      {"type": "POST", "name": "eth_call", "requests": 40000, "failures": 200, "fail_ratio": 0.005, "rps": 66.67, "...": "..."}
    ]
  },
  "errors": {
    "failed_requests": 240, "rate_limited": 180,
    "by_http_status": {"200": 60, "429": 180},
    "by_json_rpc_code": {"-32000": 60}
  },
  "checks": {
    "passed": true,
    "results": [{"name": "max_p95", "passed": true, "value": 210, "threshold": 500.0, "comparison": "<="}]
  }
}
```

| Field | Contents |
| ----- | -------- |
| `schema` | Version of this format. It changes when a field is removed or changes meaning; new fields may be added without a change. |
| `chainbench_version` | Version of Chainbench that ran the test. |
| `run` | The options the run was started with: `profile` (null for a method run), `method` (null for a profile run), `shape`, `users`, `spawn_rate`, `workers`, `test_time_s`, `seed`, `batch` and `batch_size`. Then `started_at` and `stopped_at` (UTC) and `duration_s`. |
| `target` | `host`: host and port of the target only. The full URL is never written, because it may contain an API key. `client_version`: as reported by the node (`unknown` if it doesn't say, null for WebSocket targets). `chain_id`: for EVM chains. |
| `test_data` | `source`: `fetched`, `latest_blocks`, `file` or `none` (the profile uses no test data). `size` and `block_range`: the test data the run used (with latest blocks, the range when the run started). `reference_host`: host of `--ref-url`, when given. `file`: name and SHA-256 of `--test-data-file`, when given. |
| `stats` | `total` for all requests, and `requests` with one entry per request type and name, as in Locust's stats: `requests`, `failures`, `fail_ratio` (0 to 1), `rps` (average over the run), and response times in milliseconds: `avg_ms`, `min_ms`, `max_ms`, `p50_ms`, `p90_ms`, `p95_ms`, `p99_ms`. |
| `errors` | Failed requests by HTTP status (`no response` for connection errors and timeouts) and by JSON-RPC error code, which is often returned with HTTP status 200. `rate_limited` is the number of HTTP 429 responses. Locust's failure messages are in `report.csv_failures.csv`. |
| `checks` | Results of the [thresholds](#thresholds-and-exit-codes), or null if none were set. Each result has the threshold's `name` (`max_fail_ratio`, `max_p95`, `max_p99`, `min_rps`), whether it `passed`, the measured `value` (null if the run made no requests), the `threshold`, and the `comparison` the value had to meet. |

### Monitors
Monitors are separate processes that run during the test to collect or process some additional data and metrics relevant to the test.
For example, sync-lag-monitor will collect the latest block information from the node under test, check the timestamp and compare it to current time to calculate how much the node lags behind.
You may include monitors in your test by using the `-m` or `--monitor` option and specifying the name of the monitor. At the moment, monitors only work in headless mode.

Here's an example:
```shell
chainbench start --profile evm.light --users 50 --workers 2 --test-time 12h --target https://node-url --headless --autoquit -m sync-lag-monitor
```


### Web UI Mode

Run the following command to run a load test for BSC in UI mode. It will start a web server on port 8089. 
Target is required to initialize the test data, however you may change the target endpoint later in the UI, along with the number of users, spawn rate and test time.
Do take note when changing the target option that test data initialized with an Ethereum node endpoint, for example, can only be used to test other Ethereum node endpoints.
```shell
chainbench start --profile bsc.general --workers 1 --target https://any-working-node-endpoint.com
```
If you'd like to select which profiles or more specifically which user classes to use for the test, you may start a test in Web UI Mode without specifying a profile or passing in the method argument.
```shell
chainbench start --workers 1 --target https://any-working-node-endpoint.com --profile-dir chainbench/profile/evm
```
This will start a test with all the EVM profiles and user classes available in the UI for you to select.
### Headless Mode

If you want to run a load test for BSC in headless mode, run the following command:

```shell
chainbench start --profile bsc.general --workers 4 --users 100 --test-time 1h --target https://node-url --headless --autoquit
```

It will run a load test for BSC with 4 workers, 100 users and 1 hour test time.

In practice, you will probably want to run the benchmark on a remote server. Here's the example utilizing `nohup`:

```shell
nohup chainbench start --profile bsc.general --workers 4 --users 100 --test-time 1h --target https://node-url --headless --autoquit &
```

## Other Commands
### Discover Available Methods on Endpoints
This command will discover all available rpc methods on the specified endpoint and print them to the console. List of methods that are tested are based on the `--clients` option.
```shell
chainbench discover https://node-url --clients geth,erigon
```
To list valid arguments for `--clients` option and the reference client version, run:
```shell
chainbench list clients
```
If you don't specify the `--clients` option, the tool will default to Ethereum JSON-RPC Specification (eth).

For EVM endpoints, discovery also checks whether the node is an archive node by requesting an account balance
500,000 blocks below the chain head. That is past the default pruning window of every client we know of (the largest is
Erigon 3 full mode, 262,144 blocks), so archive nodes return the balance and full nodes return an error such as
`missing trie node` or, for Besu, a `null` balance. When that state is served, block 1 is checked too, because some chains
serve their early history from a separate legacy node (OP Mainnet before Bedrock, Arbitrum One before Nitro).
On chains shorter than 500,000 blocks only block 1 is checked.

The result is reported as undetermined, with the reason, when the answers can't tell the two apart:
- the request failed or the error isn't a known pruned-state error, e.g. a rate limit, an HTTP error or a timeout;
- the chain has no blocks after genesis yet;
- the node is still indexing its state history (geth path scheme archive nodes after a restart);
- the chain is shorter than 500,000 blocks and block 1 is served, so a full node may still hold all historical state;
- state 500,000 blocks back is served but block 1 is refused: either an archive node whose early history is served by a
  separate legacy node, or a full node configured with a very long pruning window.

A node that serves state 500,000 blocks back but answers block 1 with op-geth's "no historical RPC is available" error is reported
as an archive node, with a note that pre-Bedrock state needs a legacy node.

When the endpoint answers HTTP 429, discovery slows down: every request waits out the `Retry-After` delay (or a
growing delay with jitter) and fewer requests run at once. A method is reported as failed only after 120 seconds of
retrying, or once the endpoint has answered nothing but 429 for 60 seconds. If no method could be checked at all, for
example because the endpoint refuses connections, `discover` exits with status 1.

To also save the results to a file, use `--output` with a `.json` or `.csv` file name:
```shell
chainbench discover https://node-url --clients geth --output results.json
```
Only the endpoint's scheme, host and port are written to the file or printed, so access keys in the URL path, query or
user info are not saved or shown. A key that is part of the host name itself still is. The file is written once discovery
finishes; an interrupted run leaves any existing file unchanged.

### Solana Yellowstone gRPC benchmarks

`chainbench grpc` benchmarks Solana Yellowstone (Geyser) gRPC endpoints. It delegates
to the bundled [`chainbench-grpc`](https://github.com/chainstacklabs/chainbench-grpc) binary
(shipped on `PATH` in the Docker image), so flags after the mode are passed straight
through to that tool:

```shell
# absolute latency of a single endpoint
chainbench grpc latency --url https://grpc.example.com --token YOUR_TOKEN

# compare two endpoints (win rate + relative latency)
chainbench grpc race -u https://ep1 -t t1 -u https://ep2 -t t2 --transactions 5000

# stream throughput / slot lifecycle / full report
chainbench grpc throughput --url https://grpc.example.com --duration 60
chainbench grpc slots --url https://grpc.example.com --target-slots 100

# the binary renders its own help
chainbench grpc latency --help
```

Modes: `race`, `latency`, `throughput`, `slots`, `full`. When running outside the
Docker image, install the `chainbench-grpc` binary and ensure it is on `PATH`.

## License
This project is licensed under the [Apache 2.0 License](LICENSE).

## Development
- [Contributing](CONTRIBUTING.md)
- [Agents](AGENTS.md)