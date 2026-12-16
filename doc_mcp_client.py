"""Bridge synchronous benchmark workers to one isolated stdio MCP session."""
import asyncio
from concurrent.futures import TimeoutError
import json
import os
from pathlib import Path
import sys
from threading import Event, Thread

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class NumericTools:
    def __enter__(self):
        self.ready=Event()
        self.stop=None
        self.session=None
        self.failure=None
        self.thread=Thread(target=self.run,daemon=True)
        self.thread.start()
        if not self.ready.wait(25) or self.session is None:
            raise RuntimeError('Local MCP start failed') from self.failure
        return self

    def run(self):
        try:
            asyncio.run(self.serve())
        except Exception as error:
            self.failure=error
            self.ready.set()

    async def serve(self):
        allowed={'SYSTEMROOT','WINDIR','SYSTEMDRIVE','PATH','TEMP','TMP','USERPROFILE','APPDATA','LOCALAPPDATA','PATHEXT'}
        env={k:v for k,v in os.environ.items() if k.upper() in allowed}
        env.update(PYTHONUTF8='1',OPENBLAS_NUM_THREADS='1')
        command=StdioServerParameters(command=sys.executable,args=[str(Path(__file__).with_name('doc_mcp.py'))],env=env)
        async with stdio_client(command) as (incoming,outgoing), ClientSession(incoming,outgoing) as session:
            await asyncio.wait_for(session.initialize(),timeout=12)
            discovered=await asyncio.wait_for(session.list_tools(),timeout=8)
            assert {'evaluate_formula','evaluate_policy'}.issubset({t.name for t in discovered.tools})
            self.session=session
            self.stop=asyncio.Event()
            self.loop=asyncio.get_running_loop()
            self.ready.set()
            await self.stop.wait()

    async def _call(self,name,arguments):
        result=await self.session.call_tool(name,arguments)
        if result.isError:
            return None
        if result.structuredContent is not None:
            return result.structuredContent
        for part in result.content:
            if part.type=='text':
                return json.loads(part.text)
        return None

    def call(self,name,arguments):
        if self.failure or not self.thread.is_alive():
            return None
        future=asyncio.run_coroutine_threadsafe(self._call(name,arguments),self.loop)
        try:
            return future.result(timeout=12)
        except TimeoutError:
            future.cancel()
            return None
        except (OSError,RuntimeError,ValueError):
            return None

    def __exit__(self,*exc):
        if self.stop and self.thread.is_alive():
            self.loop.call_soon_threadsafe(self.stop.set)
            self.thread.join(timeout=15)
