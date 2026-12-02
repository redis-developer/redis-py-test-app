"""
Main test execution engine with multi-threading support.
"""

import asyncio
import time
import threading
import signal
from typing import List, Optional

from config import RunnerConfig
from redis_client import RedisClient, AsyncRedisClient
from workloads import WorkloadFactory, AsyncWorkloadFactory, initialize_value_cache
from logger import setup_logging
from metrics import setup_metrics


class _BaseTestRunner:
    """Setup and reporting shared by the sync and async test runners."""

    def __init__(self, config: RunnerConfig):
        self.config = config
        self.logger = setup_logging(config.log_level, config.log_file).get_logger()
        self.metrics = setup_metrics(
            otel_endpoint=config.otel_endpoint,
            service_name=config.otel_service_name,
            service_version=config.otel_service_version,
            otel_export_interval_ms=config.otel_export_interval_ms,
            app_name=config.app_name,
            instance_id=config.instance_id,
            run_id=config.run_id,
            version=config.version,
        )

    def _log_stats(self):
        """Log the overall stats collected so far."""
        stats = self.metrics.get_overall_stats()

        success_rate = (
            stats.get("successful_operations", 0) / stats.get("total_operations", 0)
            if stats.get("total_operations", 0) > 0
            else 0
        )
        self.logger.info(
            f"Stats: {stats.get('total_operations', 0):,} ops, "
            f"{stats.get('overall_throughput', 0):.1f} ops/sec avg, "
            f"{success_rate:.2%} success rate"
        )

    def _output_final_summary(self, **summary_kwargs):
        """Output final test summary - to file if --output-file specified, otherwise to stdout.

        Args:
            summary_kwargs: Per-client worker counts for the stdout summary,
                for example `threads_per_client=10`.
        """
        try:
            if self.config.output_file:
                # Write final summary to file
                self.metrics.export_final_summary_to_json(self.config.output_file)
                self.logger.info(
                    f"Final test summary exported to {self.config.output_file}"
                )
            elif not self.config.quiet:
                # Print final summary to stdout (unless quiet mode) with config info
                self.metrics.print_summary(
                    clients=self.config.test.clients, **summary_kwargs
                )

        except Exception as e:
            self.logger.error(f"Failed to output final summary: {e}")


class TestRunner(_BaseTestRunner):
    """Main test runner that orchestrates Redis load testing."""

    def __init__(self, config: RunnerConfig):
        super().__init__(config)

        # Test control
        self._stop_event = threading.Event()
        self._worker_threads: List[threading.Thread] = []
        self._stats_thread: Optional[threading.Thread] = None
        self._redis_clients: List[RedisClient] = []

        # Thread health tracking
        self._thread_lock = threading.Lock()
        self._failed_threads = 0
        self._started_threads = 0

        # Setup signal handlers for graceful shutdown
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _signal_handler(self, signum, frame):
        """Handle shutdown signals gracefully."""
        self.logger.info(f"Received signal {signum}, initiating graceful shutdown...")
        self.stop()

    def _create_redis_client(self) -> RedisClient:
        """Create a single Redis client instance."""
        return RedisClient(self.config.redis)

    def _worker_thread(
        self, client_id: int, thread_id: int, shared_client: RedisClient
    ):
        """Worker thread that executes workload operations with a shared Redis client."""
        thread_name = f"Client-{client_id}-Thread-{thread_id}"
        self.logger.debug(f"Starting {thread_name}")

        # Mark thread as started
        with self._thread_lock:
            self._started_threads += 1

        workload = None

        try:
            # Create workload using the shared Redis client
            workload = WorkloadFactory.create_workload(
                self.config.test.workload, shared_client
            )
            self.logger.info(f"{thread_name}: Using shared Redis client")

            # Calculate per-thread target ops/sec
            total_threads = (
                self.config.test.clients * self.config.test.threads_per_client
            )
            thread_target_ops = None
            if self.config.test.target_ops_per_second:
                thread_target_ops = (
                    self.config.test.target_ops_per_second / total_threads
                )

            # Run workload
            start_time = time.time()
            operation_count = 0

            while not self._stop_event.is_set():
                try:
                    # Execute operation
                    ops_executed = workload.execute_operation()

                    # Update operation count for rate limiting
                    operation_count += ops_executed if ops_executed > 0 else 0

                    # Rate limiting
                    if thread_target_ops:
                        elapsed = time.time() - start_time
                        expected_ops = elapsed * thread_target_ops
                        if operation_count > expected_ops:
                            sleep_time = (
                                operation_count - expected_ops
                            ) / thread_target_ops
                            if sleep_time > 0:
                                time.sleep(min(sleep_time, 0.1))  # Cap sleep time

                except Exception as e:
                    self.logger.exception(
                        f"{thread_name}: Error in operation: {e}", stack_info=False
                    )
                    time.sleep(0.1)  # Brief pause on error

            self.logger.debug(f"{thread_name}: Completed {operation_count} operations")

        except Exception as e:
            # Handle workload creation or execution failure
            self.logger.error(f"{thread_name}: Error: {e}")

            # Track failed thread and check if we should stop the entire test
            with self._thread_lock:
                self._failed_threads += 1
                failed_count = self._failed_threads
                total_threads = (
                    self.config.test.clients * self.config.test.threads_per_client
                )

            self.logger.error(
                f"{thread_name}: Stopping this thread due to error ({failed_count}/{total_threads} threads failed)"
            )

            # If all threads have failed, stop the entire test
            if failed_count >= total_threads:
                self.logger.error("All worker threads failed. Stopping test.")
                self._stop_event.set()

            return

        finally:
            # Cleanup
            if workload and hasattr(workload, "cleanup"):
                try:
                    workload.cleanup()
                except Exception as e:
                    self.logger.warning(
                        f"{thread_name}: Error during workload cleanup: {e}"
                    )

            # Note: Redis clients are shared and will be closed by the main thread
            self.logger.debug(f"{thread_name}: Thread finished")

    def _stats_reporter(self):
        """Background thread for periodic stats reporting."""
        while not self._stop_event.is_set():
            try:
                time.sleep(self.config.metrics_interval)

                if not self.config.quiet:
                    self._log_stats()
                    # self.metrics.reset_interval_metrics()

            except Exception as e:
                self.logger.error(f"Error in stats reporter: {e}")

    def start(self):
        """Start the load test."""
        self.logger.info("Starting Redis load test...")
        self.logger.info(f"Run ID: {self.config.run_id}")
        self.logger.info(
            f"Configuration: {self.config.test.clients} Redis clients, {self.config.test.threads_per_client} threads per client"
        )

        # Log duration configuration
        if self.config.test.duration:
            self.logger.info(f"Test duration: {self.config.test.duration} seconds")
        else:
            self.logger.info("Test duration: unlimited (until interrupted)")

        try:
            # Create Redis clients (one per client instance)
            self.logger.info(
                f"Creating {self.config.test.clients} Redis client instances..."
            )
            for client_id in range(self.config.test.clients):
                try:
                    self.logger.info(
                        f"Client-{client_id}: Starting creation of Redis client..."
                    )
                    client = self._create_redis_client()
                    self._redis_clients.append(client)
                    self.logger.info(
                        f"Client-{client_id}: Successfully added Redis client"
                    )
                except Exception as e:
                    self.logger.error(f"Failed to create Redis client {client_id}: {e}")
                    # Clean up any created clients and exit
                    for existing_client in self._redis_clients:
                        existing_client.close()
                    raise e

            # Initialize value cache for better performance (before creating threads)
            self.logger.info("Initializing value cache for optimal performance...")
            initialize_value_cache(self.config.test.workload)
            self.logger.info("Value cache initialized successfully")

            # Start stats reporter
            if not self.config.quiet:
                self._stats_thread = threading.Thread(
                    target=self._stats_reporter, daemon=True
                )
                self._stats_thread.start()

            # Start worker threads (multiple threads per Redis client)
            for client_id in range(self.config.test.clients):
                shared_client = self._redis_clients[client_id]
                for thread_id in range(self.config.test.threads_per_client):
                    thread = threading.Thread(
                        target=self._worker_thread,
                        args=(client_id, thread_id, shared_client),
                        name=f"Client-{client_id}-Thread-{thread_id}",
                    )
                    thread.daemon = True
                    thread.start()
                    self._worker_threads.append(thread)

            self.logger.info(
                f"Started {len(self._worker_threads)} worker threads across {self.config.test.clients} Redis clients ({self.config.test.threads_per_client} threads per client)"
            )

            # Give threads a moment to initialize and report their status
            time.sleep(1.0)

            with self._thread_lock:
                successful_threads = self._started_threads - self._failed_threads
                if self._failed_threads > 0:
                    self.logger.warning(
                        f"Thread health: {successful_threads}/{self._started_threads} threads started successfully"
                    )
                else:
                    self.logger.info(
                        f"Thread health: All {successful_threads} threads started successfully"
                    )

            # Wait for completion or interruption
            if self.config.test.duration:
                # Wait for specified duration
                self.logger.info(
                    f"Running test for {self.config.test.duration} seconds..."
                )
                try:
                    # Check stop event every second while waiting for duration
                    start_time = time.time()
                    while not self._stop_event.is_set():
                        elapsed = time.time() - start_time
                        if elapsed >= self.config.test.duration:
                            self.logger.info("Test duration completed")
                            break
                        time.sleep(min(1, self.config.test.duration - elapsed))
                except KeyboardInterrupt:
                    self.logger.info("Test interrupted by user")
            else:
                # Wait for interruption (unlimited duration)
                try:
                    while not self._stop_event.is_set():
                        time.sleep(1)
                except KeyboardInterrupt:
                    self.logger.info("Test interrupted by user")

        except Exception as e:
            self.logger.error(f"Error during test execution: {e}")
            raise

        finally:
            self.stop()

    def stop(self):
        """Stop the load test gracefully."""
        if self._stop_event.is_set():
            return  # Already stopping

        self.logger.info("Stopping load test...")
        self._stop_event.set()

        # Wait for worker threads to complete
        for thread in self._worker_threads:
            try:
                thread.join(timeout=5.0)
                if thread.is_alive():
                    self.logger.warning(f"Thread {thread.name} did not stop gracefully")
            except Exception as e:
                self.logger.warning(f"Error joining thread {thread.name}: {e}")

        # Close shared Redis clients
        for i, client in enumerate(self._redis_clients):
            try:
                client.close()
                self.logger.debug(f"Closed Redis client {i}")
            except Exception as e:
                self.logger.warning(f"Error closing Redis client {i}: {e}")

        # Output final test summary
        self._output_final_summary(
            threads_per_client=self.config.test.threads_per_client
        )

        self.logger.info("Load test stopped")


class AsyncTestRunner(_BaseTestRunner):
    """Test runner that executes workloads using asyncio coroutines."""

    # Seconds to wait on stop for workers to finish their current operation
    # before cancelling them, like the sync runner's thread join timeout.
    _STOP_TIMEOUT = 5.0

    def __init__(self, config: RunnerConfig):
        super().__init__(config)

        # Test control. _stop_event is created in _run(), inside the running loop.
        self._stop_event: Optional[asyncio.Event] = None
        self._worker_tasks: List[asyncio.Task] = []
        self._stats_task: Optional[asyncio.Task] = None
        self._async_clients: List[AsyncRedisClient] = []

        # Worker health tracking
        self._failed_workers = 0

    def _signal_handler(self, signum):
        """Handle shutdown signals gracefully."""
        self.logger.info(f"Received signal {signum}, initiating graceful shutdown...")
        self._stop_event.set()

    async def _async_worker(
        self, client_id: int, coroutine_id: int, shared_client: AsyncRedisClient
    ):
        """Coroutine that executes workload operations with a shared Redis client."""
        worker_name = f"Client-{client_id}-Coroutine-{coroutine_id}"
        self.logger.debug(f"Starting {worker_name}")

        total_workers = (
            self.config.test.clients * self.config.test.coroutines_per_client
        )
        workload = None

        try:
            # Create workload using the shared Redis client
            workload = AsyncWorkloadFactory.create_workload(
                self.config.test.workload, shared_client
            )
            self.logger.info(f"{worker_name}: Using shared async Redis client")

            # Calculate per-coroutine target ops/sec
            worker_target_ops = None
            if self.config.test.target_ops_per_second:
                worker_target_ops = (
                    self.config.test.target_ops_per_second / total_workers
                )

            # Run workload
            start_time = time.time()
            operation_count = 0

            while not self._stop_event.is_set():
                try:
                    # Execute operation
                    ops_executed = await workload.execute_operation()

                    if ops_executed <= 0:
                        # A failed operation can return without suspending, for
                        # example MaxConnectionsError from a full pool. Yield, so
                        # the coroutines holding the connections can run.
                        await asyncio.sleep(0)
                        continue

                    # Update operation count for rate limiting
                    operation_count += ops_executed

                    # Rate limiting
                    if worker_target_ops:
                        elapsed = time.time() - start_time
                        expected_ops = elapsed * worker_target_ops
                        if operation_count > expected_ops:
                            sleep_time = (
                                operation_count - expected_ops
                            ) / worker_target_ops
                            if sleep_time > 0:
                                # Cap sleep time
                                await asyncio.sleep(min(sleep_time, 0.1))

                except Exception as e:
                    self.logger.exception(
                        f"{worker_name}: Error in operation: {e}", stack_info=False
                    )
                    await asyncio.sleep(0.1)  # Brief pause on error

            self.logger.debug(f"{worker_name}: Completed {operation_count} operations")

        except Exception as e:
            # Handle workload creation failure
            self.logger.error(f"{worker_name}: Error: {e}")

            # Track failed worker and check if we should stop the entire test
            self._failed_workers += 1
            self.logger.error(
                f"{worker_name}: Stopping this coroutine due to error "
                f"({self._failed_workers}/{total_workers} coroutines failed)"
            )

            # If all workers have failed, stop the entire test
            if self._failed_workers >= total_workers:
                self.logger.error("All worker coroutines failed. Stopping test.")
                self._stop_event.set()

        finally:
            # Cleanup
            if workload:
                try:
                    await workload.cleanup()
                except Exception as e:
                    self.logger.warning(
                        f"{worker_name}: Error during workload cleanup: {e}"
                    )

            # Note: Redis clients are shared and will be closed by _stop()
            self.logger.debug(f"{worker_name}: Coroutine finished")

    async def _stats_reporter(self):
        """Background coroutine for periodic stats reporting."""
        while True:
            try:
                await asyncio.sleep(self.config.metrics_interval)
                self._log_stats()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.logger.error(f"Error in stats reporter: {e}")

    def start(self):
        """Start the load test."""
        try:
            asyncio.run(self._run())
        except KeyboardInterrupt:
            # Only reachable before _run() installs the signal handlers
            pass

    async def _run(self):
        """Create the clients, run the workers until stopped, then shut down."""
        self._stop_event = asyncio.Event()

        # Signal handlers must be installed on the running loop
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, self._signal_handler, signum)

        self.logger.info("Starting async Redis load test...")
        self.logger.info(f"Run ID: {self.config.run_id}")
        self.logger.info(
            f"Configuration: {self.config.test.clients} Redis clients, "
            f"{self.config.test.coroutines_per_client} coroutines per client"
        )

        # Log duration configuration
        if self.config.test.duration:
            self.logger.info(f"Test duration: {self.config.test.duration} seconds")
        else:
            self.logger.info("Test duration: unlimited (until interrupted)")

        try:
            # Create Redis clients (one per client instance)
            self.logger.info(
                f"Creating {self.config.test.clients} async Redis client instances..."
            )
            for client_id in range(self.config.test.clients):
                try:
                    self.logger.info(
                        f"Client-{client_id}: Starting creation of async Redis client..."
                    )
                    client = AsyncRedisClient(self.config.redis)
                    await client.connect()
                    self._async_clients.append(client)
                    self.logger.info(
                        f"Client-{client_id}: Successfully added async Redis client"
                    )
                except Exception as e:
                    # Clients created so far are closed by _stop()
                    self.logger.error(
                        f"Failed to create async Redis client {client_id}: {e}"
                    )
                    raise

            # Initialize value cache for better performance (before creating workers)
            self.logger.info("Initializing value cache for optimal performance...")
            initialize_value_cache(self.config.test.workload)
            self.logger.info("Value cache initialized successfully")

            # Start stats reporter
            if not self.config.quiet:
                self._stats_task = asyncio.create_task(self._stats_reporter())

            # Start worker coroutines (multiple coroutines per Redis client)
            for client_id in range(self.config.test.clients):
                shared_client = self._async_clients[client_id]
                for coroutine_id in range(self.config.test.coroutines_per_client):
                    self._worker_tasks.append(
                        asyncio.create_task(
                            self._async_worker(client_id, coroutine_id, shared_client),
                            name=f"Client-{client_id}-Coroutine-{coroutine_id}",
                        )
                    )

            self.logger.info(
                f"Started {len(self._worker_tasks)} worker coroutines across "
                f"{self.config.test.clients} async Redis clients "
                f"({self.config.test.coroutines_per_client} coroutines per client)"
            )

            # Wait for completion or interruption
            if self.config.test.duration:
                self.logger.info(
                    f"Running test for {self.config.test.duration} seconds..."
                )
                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(), timeout=self.config.test.duration
                    )
                except asyncio.TimeoutError:
                    self.logger.info("Test duration completed")
            else:
                await self._stop_event.wait()

        except Exception as e:
            self.logger.error(f"Error during test execution: {e}")
            raise

        finally:
            await self._stop()

    async def _stop(self):
        """Stop the load test gracefully."""
        self.logger.info("Stopping load test...")
        self._stop_event.set()

        # Wait for worker coroutines to finish their current operation
        if self._worker_tasks:
            _, pending = await asyncio.wait(
                self._worker_tasks, timeout=self._STOP_TIMEOUT
            )
            for task in pending:
                self.logger.warning(
                    f"Coroutine {task.get_name()} did not stop gracefully, cancelling"
                )
                task.cancel()

            results = await asyncio.gather(*self._worker_tasks, return_exceptions=True)
            for task, result in zip(self._worker_tasks, results):
                if isinstance(result, Exception):
                    self.logger.warning(f"Coroutine {task.get_name()} raised: {result}")

        # Stop stats reporter
        if self._stats_task:
            self._stats_task.cancel()
            try:
                await self._stats_task
            except asyncio.CancelledError:
                pass

        # Close shared Redis clients
        for i, client in enumerate(self._async_clients):
            try:
                await client.close()
                self.logger.debug(f"Closed async Redis client {i}")
            except Exception as e:
                self.logger.warning(f"Error closing async Redis client {i}: {e}")

        # Output final test summary
        self._output_final_summary(
            coroutines_per_client=self.config.test.coroutines_per_client
        )

        self.logger.info("Load test stopped")
