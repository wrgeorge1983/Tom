# Tom Smykowski Roadmap

Tom is a broker for unattended network automation and for shared or remote
agents: services, scheduled jobs, and tools that need inventory, stored
credentials, per-device concurrency control, caching, and parsing behind one
API. Interactive personal device access is not the target.

Completed work is recorded in the release tags and git history.

## Now

Reliability of the path that touches devices.

- Upgrade asyncssh to 2.24 or later
  - Where the system has nettle 4, 2.21.0 crashes the whole worker when a
    connection uses a umac MAC. The worker image has nettle 3, until its base
    image changes.
- Netmiko's `arista_eos` driver
  - `services/worker/tests/test_live_devices.py` passes on EOS 4.8.3 with
    Netmiko's `dell_force10` and Scrapli's `arista_eos`. Netmiko's `arista_eos`
    cannot log in there, because that EOS does not confirm `terminal width`. It
    has not been run on a newer EOS.

## Next

- Command policy and audit
  - Per-identity policy (API key or JWT) separating read-only commands from
    configuration pushes
  - Allow and deny patterns for commands
  - Audit record of who ran what on which device
- Non-interactive authentication for agents and CLI use
  - A path that does not need a browser login per session, such as scoped API
    keys or a device-code flow with refresh
- User-context credentials
  - Pass the authenticated identity through to workers
  - Look up credentials by user, or by user and device
  - Lets different users have different access to the same devices
- Device health
  - Circuit breakers for devices that keep failing
  - Worker health monitoring

## Later

- Local mode: run the device-session layer as a CLI without Redis, Vault, or
  the controller, so the same adapter code serves a laptop and a deployment
- Credential plugins: Nautobot Secrets (#9), NetBox (#10)
- Plugin system for device adapters
- Python client library
- Tom as a worker for Nautobot (#6)
- Tom as a runner or inventory source for NUTS (#7)

## Parked

Not planned. Listed so the decision is visible.

- Genie parser integration
- Jinja2 templating for command generation
- gRPC/gNMI support
- Go client library: `tomclient` already exposes its `tomapi` package
- RBAC from arbitrary JWT claims and OAuth2 scopes: superseded by command
  policy
- Token refresh flow: superseded by non-interactive authentication

## Housekeeping

- Close #5: the NetBox inventory plugin shipped in v0.14.0
- The worker's signal handler calls the async `worker.stop()` without awaiting
  it, and SAQ replaces the handler when it starts. Remove it or make it work.
- Type-check errors in the worker, mostly item access on SAQ's context
- `TomQueue` carries its own version of SAQ's Redis sweep, so that a job being
  started is not taken for an abandoned one. Compare it with
  `RedisQueue.sweep` when upgrading SAQ. Remove it if SAQ closes the gap
  itself (tobymao/saq pull request 329); a test in `test_sweep.py` fails when
  that happens.
