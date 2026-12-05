"""One-shot initial history catch-up, using the application's same lease/checkpoint logic."""
import asyncio
import json
from app.core.database import engine
from app.modules.product.jst_sync import run_sync

async def main():
    try:
        result=await run_sync(max_pages=2000)
        print(json.dumps({'initial_history_run':result}),flush=True)
    finally:
        await engine.dispose()

asyncio.run(main())
