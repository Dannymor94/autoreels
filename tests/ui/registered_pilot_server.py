"""Signal bridge for the isolated local/CI registered pilot only."""
import uvicorn


class PilotServer(uvicorn.Server):
    def __init__(self, config, worker_stop):
        super().__init__(config)
        self.worker_stop = worker_stop

    def handle_exit(self, sig, frame):
        # Uvicorn may drain accepted HTTP for an arbitrary interval after
        # SIGINT/SIGTERM. Notify the worker before that drain begins.
        self.worker_stop.set()
        super().handle_exit(sig, frame)

    async def shutdown(self, sockets=None):
        # Also cover a programmatic graceful shutdown, with no OS signal.
        self.worker_stop.set()
        await super().shutdown(sockets=sockets)
