import subprocess

import anyio


async def bash(command: str) -> str:
    """Run a bash command and return its output.

    Args:
        command: The command to run.
    """
    result = await anyio.run_process(["bash", "-c", command], stderr=subprocess.STDOUT, check=False)
    return result.stdout.decode().strip() or f"(exit {result.returncode}, no output)"
