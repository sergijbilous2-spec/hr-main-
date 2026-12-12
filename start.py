import persist
persist.start()
import asyncio
import os
import sys


async def run_cmd(*args: str):
    label = " ".join(args)
    while True:
        proc = await asyncio.create_subprocess_exec(*args)
        code = await proc.wait()
        print(f"[{label}] завершився з кодом {code}, перезапуск через 3 сек...", flush=True)
        await asyncio.sleep(3)


async def main():
    port = os.getenv("PORT", "10000")
    await asyncio.gather(
        run_cmd(sys.executable, "-m", "uvicorn", "web_app:app", "--host", "0.0.0.0", "--port", port),
        run_cmd(sys.executable, "poster_userbot.py"),
    )


if __name__ == "__main__":
    asyncio.run(main())