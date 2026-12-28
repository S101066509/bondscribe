"""One active worker with independent lease renewal during long external calls."""

import logging
import threading
from uuid import uuid4

from bond_agent.errors import AppError
from bond_agent.platform.db_errors import DB_ERRORS, retryable_database_error


def run_once(queue, handler, worker_id=None):
    job = queue.claim(worker_id or str(uuid4()))
    if job is None:
        return False
    stop = threading.Event()

    def record_failure(code, retry=True):
        try:
            queue.fail(job.id, job.lease_token, code, retry=retry)
        except DB_ERRORS as error:
            if not retryable_database_error(error):
                raise
            logging.getLogger(__name__).warning(
                "job_failure_waiting_for_lease_recovery"
            )
        except AppError as error:
            if error.code != "LEASE_LOST":
                raise
            logging.getLogger(__name__).warning("job_execution_lease_lost")

    def renew():
        while not stop.wait(30):
            try:
                if not queue.heartbeat(job.id, job.lease_token):
                    break
            except DB_ERRORS:
                logging.getLogger(__name__).warning("job_heartbeat_database_error")
                break

    heartbeat = threading.Thread(target=renew, daemon=True)
    heartbeat.start()
    try:
        status, result = handler(job)
        queue.finish(job.id, job.lease_token, status, result)
    except AppError as error:
        if error.code == "SOURCE_RATE_LIMITED":
            queue.defer_source(
                job.id, job.lease_token, error.details["retry_after_seconds"]
            )
        else:
            record_failure(
                error.code,
                retry=error.code
                not in {"JOB_MODEL_CONFIG_MISMATCH", "JOB_MODEL_MODE_MISMATCH"},
            )
    except DB_ERRORS as error:
        retryable = retryable_database_error(error)
        record_failure(
            "DB_TRANSIENT_ERROR" if retryable else "DB_DATA_ERROR", retry=retryable
        )
    except (TimeoutError, ConnectionError):
        record_failure("NETWORK_ERROR")
    except Exception:  # noqa: BLE001
        record_failure("PROCESSING_ERROR", retry=False)
    finally:
        stop.set()
        heartbeat.join(timeout=2)
    return True


def loop(runtime, stop=None):
    stop = stop or threading.Event()
    worker_id = str(uuid4())
    while not stop.is_set():
        try:
            runtime.schedule()
            if not run_once(runtime.queue, runtime.handle_job, worker_id):
                stop.wait(0.5)
        except DB_ERRORS as error:
            if not retryable_database_error(error):
                raise
            logging.getLogger(__name__).warning(
                "worker_database_temporarily_unavailable"
            )
            stop.wait(2)
        except AppError as error:
            logging.getLogger(__name__).warning(
                "worker_schedule_failed: %s", error.code
            )
            stop.wait(2)
