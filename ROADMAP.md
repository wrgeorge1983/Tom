# Tom Smykowski Roadmap

Tom is a broker for unattended network automation and for shared or remote
agents: services, scheduled jobs, and tools that need inventory, stored
credentials, per-device concurrency control, caching, and parsing behind one
API. Interactive personal device access is not the target.

Completed work is recorded in the release tags and git history.

## Now

Reliability of the path that touches devices.

- Cisco ASA sessions that start at an already-privileged prompt
  - These fail with `Unable to enter enable mode`
  - `password_as_secret` in adapter options is the intended fix. It is tested
    against a simulated device only; confirm it against one of the affected
    ASAs.
- Adapter options: remaining work
  - Per-request overrides on the device endpoints. Options come from
    inventory only, except on the raw endpoints.
  - Check inventory options when inventory loads, so an invalid entry is
    reported before a job is requested for that device
  - Netmiko's limit for a command's output is 10 seconds unless
    `read_timeout_override` is set, whatever `timeout` the request asks for.
    Decide whether the request timeout should raise it.
- Adapter tests: remaining work
  - Run both adapters against real network operating systems (containerlab or
    vrnetlab). The current tests use an in-process SSH server that behaves
    like a device CLI.
  - Cover the job functions that sit between the queue and the adapters
- Logging: volume, to talk through before changing
  - A failed connection writes the full traceback more than once: SAQ logs it,
    and Tom logs lines derived from it. One busy deployment wrote about 90,000
    lines a day, most of them tracebacks and access-log lines. Candidate: one
    summary line at WARNING, traceback at DEBUG.
  - SAQ's own INFO lines (`Processing`, `Retrying`, `Finished`) repeat what
    Tom logs for each job. Candidate: SAQ logger at WARNING by default.
  - `paramiko.transport` logs at INFO for every connection.
  - Health check and metrics scrape requests each write an access-log line.
  - Authentication writes an INFO line for every request (`Auth check`), and
    three more when the request carries a JWT.
- Device order: run the jobs for one device in the order they were accepted
  - A job waiting for a busy device is re-queued every two seconds, and
    whichever job polls first after the release gets the device. Two
    configuration pushes sent without waiting can be applied out of order.
  - Intended design: a waiting list per device in arrival order, with the
    release handing the lease to the next job. Polling stays as the fallback.
    The hard part is a waiting job that dies before its turn.
  - Decide whether a job that is retried keeps its place
  - Waiting inside the job was rejected, because each waiting job would hold a
    worker slot. So was a queue per device, because SAQ workers serve one
    fixed queue.
- A Netmiko job that times out while connecting
  - The job gives up the device, but the connection attempt carries on in its
    thread. If it succeeds, nothing closes the session.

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
- Failure reporting
  - Make a wait timeout clearly distinguishable from a completed job for
    simple clients
  - Return a concise error summary alongside the full traceback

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
