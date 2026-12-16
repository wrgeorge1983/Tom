# Adapter Options

Adapter options are per-device connection settings: timeouts, SSH algorithms, and how the enable secret is supplied. They come from inventory, travel with each job, and are applied by the worker when it connects.

Each adapter has its own set of options. An option that is not listed here is rejected, so a misspelled name fails with an error naming it. It is never silently ignored.

## Netmiko

Apart from `password_as_secret`, each option is passed to Netmiko's `ConnectHandler` under the same name.

| Option | Type | Description |
|--------|------|-------------|
| `conn_timeout` | seconds | Time allowed for the TCP connection, and then again for the SSH handshake up to login. Netmiko's default is 10. |
| `auth_timeout` | seconds | Time allowed for authentication |
| `banner_timeout` | seconds | Time allowed for the SSH banner. Netmiko's default is 15. |
| `read_timeout_override` | seconds | Time allowed for each command's output. Defaults to the request's `timeout`. |
| `global_delay_factor` | number | Multiplier for Netmiko's internal delays |
| `fast_cli` | boolean | Netmiko's `fast_cli` mode |
| `global_cmd_verify` | boolean | Whether Netmiko waits for each command to be echoed back |
| `disabled_algorithms` | mapping | SSH algorithms Paramiko must not use, by category: `kex`, `ciphers`, `macs`, `keys`, `pubkeys` |
| `password_as_secret` | boolean | Use the login password as the enable secret. Default `false`. |

## Scrapli

The timeouts are passed to the Scrapli driver under the same names. The algorithm lists are passed to asyncssh, and each one replaces asyncssh's default list for that category.

| Option | Type | Description |
|--------|------|-------------|
| `timeout_socket` | seconds | Time allowed to open the connection. Scrapli's default is 15. |
| `timeout_transport` | seconds | Time allowed for each read from the SSH connection. While commands run, defaults to the same limit as `timeout_ops`. |
| `timeout_ops` | seconds | Time allowed for each command's output. Defaults to the request's `timeout`. |
| `kex_algs` | list | Key exchange algorithms to offer |
| `encryption_algs` | list | Encryption algorithms to offer |
| `mac_algs` | list | MAC algorithms to offer |
| `server_host_key_algs` | list | Server host key algorithms to accept |
| `password_as_secret` | boolean | Use the login password as the enable secret. Default `false`. |

## Command Timeouts

The `timeout` on an API request limits each attempt at the job, including connecting. By default a command may take all of it, so a device with slow commands needs only a longer `timeout`.

`read_timeout_override` (Netmiko) and `timeout_ops` (Scrapli) set a separate limit for each command. Use them to fail sooner than `timeout` when a device stops answering. They cannot extend `timeout`.

`read_timeout_override` also applies while Netmiko logs in. Some of its drivers wait for that limit to run out as a normal part of logging in, so a high value can make connecting slow.

## Enable Secret

With `password_as_secret`, the worker gives the adapter the login password as the enable secret. Netmiko receives it as `secret`, and Scrapli as `auth_secondary`.

Netmiko's `cisco_asa` driver behaves differently depending on whether it has a secret. Without one it runs `login` on every session. With one it checks the prompt first, and sends `enable` only when the session is not already privileged. Set `password_as_secret` for ASAs that place the user directly at a privileged prompt.

## Where Options Are Set

| Inventory | Where |
|-----------|-------|
| [YAML](inventory-yaml.md#adapter-options) | `adapter_options` on the device entry |
| [SolarWinds](inventory-solarwinds.md#adapter-options) | `adapter_options` in a mapping's `action` |
| [Nautobot](inventory-nautobot.md#adapter-options) | A JSON custom field, or a mapping in config context |
| [NetBox](inventory-netbox.md#adapter-options) | A JSON custom field, or a mapping in config context |

The device endpoints (`send_command`, `send_commands` and `send_configs`) also take `adapter_options` in the request body. They are added to the device's inventory options for that request only, and replace the ones with the same name. Set an option to `null` to use the adapter's default instead of the inventory's value.

```json
{
  "command": "show version",
  "wait": true,
  "timeout": 60,
  "adapter_options": {"conn_timeout": 30}
}
```

The raw endpoints (`/api/raw/send_netmiko_command` and `/api/raw/send_scrapli_command`) take `adapter_options` in the request body, since they do not use inventory.

## Examples

A device that is slow to accept connections and slow to show its SSH banner:

```yaml
adapter_options:
  conn_timeout: 30
  banner_timeout: 30
```

A device that only offers a legacy key exchange, reached through Scrapli:

```yaml
adapter_options:
  kex_algs:
    - diffie-hellman-group1-sha1
```

A device that only offers a CBC cipher, reached through Scrapli. Netmiko offers these ciphers by default:

```yaml
adapter_options:
  encryption_algs:
    - 3des-cbc
```

A device that advertises a key exchange algorithm it does not handle correctly, reached through Netmiko:

```yaml
adapter_options:
  disabled_algorithms:
    kex:
      - diffie-hellman-group-exchange-sha256
```

A device whose key exchange is too slow, reached through Netmiko. Dell OS9 on the S4048-ON answers `diffie-hellman-group-exchange-sha1` with an 8192-bit group, which can take a worker with little CPU longer than `conn_timeout`:

```yaml
adapter_options:
  disabled_algorithms:
    kex:
      - diffie-hellman-group-exchange-sha1
```

A Cisco ASA that logs the user in at a privileged prompt:

```yaml
adapter_options:
  password_as_secret: true
```

## Invalid Options

Options are checked when a job is created. A request for a device whose inventory entry has an invalid option fails with a message such as:

```text
Inventory entry for 'router1' is invalid: adapter_options.con_timeout: Extra inputs are not permitted
```

An invalid option in a request is rejected with a 400.

Inventory is also checked before any job needs it:

- **YAML:** every entry is checked when the controller starts. Invalid ones are logged as errors, and the other devices keep working.
- **SolarWinds:** mappings are checked when the controller starts, and an invalid one stops it.
- **Nautobot and NetBox:** devices are checked whenever inventory is listed or exported, and invalid ones are logged as errors.
