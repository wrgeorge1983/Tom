# Tom Smykowski Roadmap

Tom is a broker for unattended network automation and for shared or remote
agents: services, scheduled jobs, and tools that need inventory, stored
credentials, per-device concurrency control, caching, and parsing behind one
API. Interactive personal device access is not the target.

Completed work is recorded in the release tags and git history.

## Now

Reliability of the path that touches devices.

- Jobs aborted by SAQ's sweep
  - SAQ's periodic sweep aborts any job in the active list whose stored status
    is not yet `ACTIVE`, and every job is in that state for a moment after each
    dequeue
  - Seen as healthy jobs ending `aborted` with the error `swept`
  - Device-busy polling multiplies the dequeues, and with them the exposure
  - Not fixed as of SAQ 0.26.5. Upstream has declined to change the Redis
    queue (tobymao/saq issues 277, 310 and 315) and leaves a grace window to
    the client. A further fix is proposed in pull request 329.
  - Reading SAQ's sweep, a swept job that still has retries is re-queued by
    the sweep itself, so it can also run a second time. Not reproduced in Tom.
  - Options: a queue subclass whose sweep leaves a job alone until it has seen
    it not yet active on two consecutive sweeps; a longer sweep interval,
    which lowers the rate without removing the race; fewer dequeues, through
    the device-busy polling change below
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
  - `Starting job` is logged at INFO on every poll of a busy device, every two
    seconds for each waiting job.
  - `paramiko.transport` logs at INFO for every connection.
  - Health check and metrics scrape requests each write an access-log line.
  - Authentication writes an INFO line for every request (`Auth check`), and
    three more when the request carries a JWT.
- Device-busy polling, to talk through
  - A job waiting for a busy device is re-queued every two seconds. Each poll
    is a dequeue, with its own log lines and Redis writes, and jobs are not
    served in arrival order.
  - Alternatives: wait for the lease inside the job, or queue per device.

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
