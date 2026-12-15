"""How a job's results are keyed when a command appears more than once."""


def result_keys(commands: list[str]) -> list[str]:
    """A distinct key for each command, in order.

    The command itself, then 'command_1', 'command_2' and so on for repeats.
    """
    keys: list[str] = []
    for command in commands:
        key = command
        repeat = 0
        while key in keys:
            repeat += 1
            key = f"{command}_{repeat}"
        keys.append(key)
    return keys
