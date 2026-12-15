"""An SSH server that behaves like a network device's CLI.

The adapters connect to it over real SSH, so tests exercise Netmiko, Scrapli
and their transports rather than stand-ins for them.
"""

import asyncio
from dataclasses import dataclass, field

import asyncssh

HOST_KEY = asyncssh.generate_private_key("ssh-ed25519")


@dataclass
class FakeDevice:
    hostname: str = "router1"
    username: str = "admin"
    password: str = "login-password"
    # Sessions start at the '>' prompt and must 'enable' with the login password.
    requires_enable: bool = False
    # Key exchange algorithms the server offers. None means asyncssh's defaults.
    kex_algs: list[str] | None = None
    # Seconds the 'show slow' command takes to answer.
    slow_command_seconds: float = 3.0

    outputs: dict[str, str] = field(
        default_factory=lambda: {
            "show version": "Fake IOS Software, Version 15.2(4)E10",
            "show clock": "12:00:00.000 UTC Mon Dec 14 2026",
        }
    )
    config_lines: list[str] = field(default_factory=list)
    # Every line a client has sent, passwords excluded.
    commands: list[str] = field(default_factory=list)
    privileged_sessions: int = 0
    port: int = 0

    _server: asyncssh.SSHAcceptor | None = None

    async def start(self) -> None:
        device = self

        class Server(asyncssh.SSHServer):
            def begin_auth(self, username: str) -> bool:
                return True

            def password_auth_supported(self) -> bool:
                return True

            def validate_password(self, username: str, password: str) -> bool:
                return username == device.username and password == device.password

        options = {}
        if self.kex_algs is not None:
            options["kex_algs"] = self.kex_algs

        self._server = await asyncssh.create_server(
            Server,
            "127.0.0.1",
            0,
            server_host_keys=[HOST_KEY],
            process_factory=self._session,
            **options,
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _session(self, process: asyncssh.SSHServerProcess) -> None:
        privileged = not self.requires_enable
        configuring = False

        def prompt() -> str:
            if configuring:
                return f"{self.hostname}(config)#"
            return f"{self.hostname}{'#' if privileged else '>'}"

        def reply(text: str = "") -> None:
            process.stdout.write(f"{text}\n{prompt()}" if text else prompt())

        if privileged:
            self.privileged_sessions += 1
        process.stdout.write(prompt())

        try:
            while True:
                line = await process.stdin.readline()
                if not line:
                    break
                command = line.strip()
                if command:
                    self.commands.append(command)

                if command == "exit" and not configuring:
                    break
                elif command == "enable" and not privileged:
                    process.stdout.write("Password: ")
                    process.channel.set_echo(False)
                    entered = (await process.stdin.readline()).strip()
                    process.channel.set_echo(True)
                    process.stdout.write("\n")
                    if entered == self.password:
                        privileged = True
                        self.privileged_sessions += 1
                        reply()
                    else:
                        reply("% Access denied")
                elif command == "configure terminal" and privileged:
                    configuring = True
                    reply("Enter configuration commands, one per line.  End with CNTL/Z.")
                elif command in ("end", "exit") and configuring:
                    configuring = False
                    reply()
                elif configuring and command:
                    self.config_lines.append(command)
                    reply()
                elif command == "show slow":
                    await asyncio.sleep(self.slow_command_seconds)
                    reply("slow output")
                elif command in self.outputs:
                    reply(self.outputs[command])
                else:
                    reply()
        except (asyncssh.BreakReceived, asyncssh.TerminalSizeChanged):
            pass
        finally:
            process.exit(0)
