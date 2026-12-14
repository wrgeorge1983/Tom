# Tom Smykowski Roadmap

Tom is a broker for unattended network automation and for shared or remote
agents: services, scheduled jobs, and tools that need inventory, stored
credentials, per-device concurrency control, caching, and parsing behind one
API. Interactive personal device access is not the target.

Completed work is recorded in the release tags and git history.

## Now

Reliability of the path that touches devices.

- Retry budget overruns
  - Jobs have been observed being re-attempted far past their retry budget on
    1.4.8, alongside repeated Paramiko `No existing session` connection
    failures
  - Trace why the budget is exceeded
  - Determine whether a controller wait timeout leaves the job retrying with
    no caller waiting for it
- Adapter options end to end
  - Carry `adapter_options` from inventory through the job models to Netmiko
    and Scrapli
  - Cover connection and read timeouts, SSH algorithm settings, and
    enable/secret handling
  - Let the Nautobot and NetBox inventory plugins populate `adapter_options`
    instead of always returning an empty value
- Cisco ASA sessions that start at an already-privileged prompt
  - These fail with `Unable to enter enable mode`
  - Fix through adapter options, not a `cisco_asa` special case in the adapter
- Worker tests
  - Integration tests for both adapters against a real SSH endpoint
    (containerlab or vrnetlab)
  - Cover connect, multiple commands, config push, authentication failure, and
    timeout
- Run tests in CI
  - Controller and worker suites on pull requests and before images are
    published
- API key authentication error messages
  - Distinguish a missing API key header from a present but rejected key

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
