import asyncio
import os
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    mcp_dir = os.path.abspath("../mcp-vitaos")
    env = os.environ.copy()
    env["PYTHONPATH"] = os.path.join(mcp_dir, "src")

    server_params = StdioServerParameters(
        command=os.path.join(mcp_dir, ".venv/bin/python"),
        args=["-m", "mcp_vitaos.server"],
        cwd=mcp_dir,
        env=env,
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print(f"✅ Conectado a mcp-vitaos. Herramientas detectadas ({len(tools.tools)}):")
            for t in tools.tools:
                print(f"  - {t.name}: {t.description[:70]}...")

if __name__ == "__main__":
    asyncio.run(main())
