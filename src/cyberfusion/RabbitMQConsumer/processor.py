"""Classes for processing RPC requests."""

import pwd
import subprocess
import json
from pathlib import Path
from typing import List
import functools
import logging
import threading
import traceback
from typing import Any, Optional

import grp
import pika
from cyberfusion.SystemdSupport.units import TransientUnit
from pydantic import ValidationError

from cyberfusion.RabbitMQConsumer.contracts import (
    RPCRequestBase,
    RPCResponseBase,
)
from cyberfusion.RabbitMQConsumer.exceptions import RpcCallFailedError
from cyberfusion.RabbitMQConsumer.log_server_client import LogServerClient
from cyberfusion.RabbitMQConsumer.models import (
    RPCResponseDataValidationErrors,
    RPCResponseDataValidationError,
)
from cyberfusion.RabbitMQConsumer.rabbitmq import RabbitMQ
from cyberfusion.RabbitMQConsumer.types import Locks
from cyberfusion.RabbitMQConsumer.utilities import (
    get_exchange_handler_class_request_model,
    get_exchange_handler_class_response_model,
)
import os

logger = logging.getLogger(__name__)

MESSAGE_UNEXPECTED_ERROR = "An unexpected error occurred"

MESSAGE_VALIDATION_ERROR = "Request validation failed"

RESPONSE_UNEXPECTED_ERROR = RPCResponseBase(
    success=False,
    message=MESSAGE_UNEXPECTED_ERROR,
    data=None,
)

BINARY_HANDLE = os.path.join(
    os.path.sep, "usr", "bin", "rabbitmq-consumer-handle-handler"
)


class Processor:
    """Class to process RPC requests, by passing to handler."""

    def __init__(
        self,
        *,
        module: Any,
        rabbitmq: RabbitMQ,
        channel: pika.adapters.blocking_connection.BlockingChannel,
        method: pika.spec.Basic.Deliver,
        properties: pika.spec.BasicProperties,
        locks: Locks,
        payload: dict,
        log_server_client: Optional[LogServerClient],
        decrypted_values: List[str],
    ) -> None:
        """Set attributes."""
        self.module = module
        self.rabbitmq = rabbitmq
        self.channel = channel
        self.method = method
        self.properties = properties
        self.payload = payload
        self.log_server_client = log_server_client
        self.decrypted_values = decrypted_values

        self.rpc_request_logged = False

        self.handler = module.Handler()

        # Add value of lock attribute to locks
        #
        # This prevents conflicts. I.e. the same handler operating on the same object
        # (identified by the lock attribute) simultaneously.
        #
        # If the lock attribute is None, the handler for the exchange not run
        # simultaneously in any case, regardless of the object it operates on
        # (by using the key 'dummy', which would apply to all messages).

        lock_key = self.handler.lock_attribute

        if lock_key is not None:
            lock_value = getattr(self.request, lock_key)
        else:
            lock_value = "dummy"

        if method.exchange not in locks:
            locks[method.exchange] = {}

        if lock_value not in locks[method.exchange]:
            locks[method.exchange][lock_value] = threading.Lock()

        self.lock = locks[method.exchange][lock_value]

    @property
    def request(self) -> RPCRequestBase:
        """Cast JSON body to Pydantic model."""
        request_class = get_exchange_handler_class_request_model(self.handler)

        try:
            return request_class(**self.payload)
        except ValidationError as e:
            custom_errors = []

            pydantic_errors = e.errors()

            for pydantic_error in pydantic_errors:
                custom_errors.append(
                    RPCResponseDataValidationError(
                        location=pydantic_error["loc"],
                        message=pydantic_error["msg"],
                        type=pydantic_error["type"],
                    )
                )

            body = RPCResponseBase(
                success=False,
                message=MESSAGE_VALIDATION_ERROR,
                data=RPCResponseDataValidationErrors(errors=custom_errors),
            )

            self._publish(body=body)

            raise

    def get_exchange_default_user(self) -> Optional[str]:
        """Get default user of exchange that the request was published to."""
        for exchange in self.rabbitmq.virtual_host_config.exchanges:
            if exchange.name != self.method.exchange:
                continue

            return exchange.default_user

        return None

    def get_runtime_directory(self) -> str:
        return os.path.join(
            os.path.sep, "run", f"rabbitmq-consumer-{self.rabbitmq.virtual_host_name}"
        )

    def __call__(self) -> None:
        """Process message."""
        self._acquire_lock()

        try:
            request_payload = self.request.model_dump(mode="json")

            if self.log_server_client:
                logger.info(
                    self._prefix_message("Shipping RPC request to log server...")
                )

                self.rpc_request_logged = self.log_server_client.log_rpc_request(
                    correlation_id=self.properties.correlation_id,
                    request_payload=request_payload,
                    decrypted_values=self.decrypted_values,
                    exchange_name=self.method.exchange,
                )

                if self.rpc_request_logged:
                    logger.info(
                        self._prefix_message("Shipped RPC request to log server")
                    )
                else:
                    logger.warning(
                        self._prefix_message("Failed to ship RPC request to log server")
                    )

            if not self.rabbitmq.config.mock:
                logger.info(self._prefix_message("Calling RPC handler..."))

                name = f"rabbitmq-handler.{self.properties.correlation_id}"

                runtime_directory = self.get_runtime_directory()

                response_file = os.path.join(runtime_directory, name)

                user = self.handler.user(self.request)

                if not user:
                    user = self.get_exchange_default_user()

                if not user:
                    user = self.rabbitmq.config.default_user

                Path(response_file).touch()

                try:
                    uid = pwd.getpwnam(user).pw_uid
                    gid = grp.getgrnam(user).gr_gid
                except KeyError:
                    raise ValueError("User or group doesn't exist")

                os.chown(response_file, uid, gid)

                php_version = self.handler.php_version(self.request)

                nodejs_version = self.handler.nodejs_version(self.request)

                command = [
                    BINARY_HANDLE,
                    "--exchange-name",
                    self.method.exchange,
                    "--response-file",
                    response_file,
                ]

                response_model = get_exchange_handler_class_response_model(self.handler)

                properties = {}

                cpu_limit = self.rabbitmq.config.resources.cpu_limit

                if cpu_limit:
                    properties["CPUQuota"] = [cpu_limit]

                memory_limit = self.rabbitmq.config.resources.memory_limit

                if memory_limit:
                    properties["MemoryMax"] = [memory_limit]

                if user:
                    properties["User"] = [user]
                    properties["Group"] = [user]

                bind_read_only_paths = []

                if php_version:
                    bind_read_only_paths.append(
                        f"/usr/bin/php{php_version}:/usr/bin/php"
                    )

                if nodejs_version:
                    for binary in ["node", "npm", "npx"]:
                        bind_read_only_paths.append(
                            f"/usr/local/lib/nodejs/{nodejs_version}/bin/{binary}:/usr/bin/{binary}"
                        )

                properties["BindReadOnlyPaths"] = bind_read_only_paths

                try:
                    TransientUnit.run_sync(
                        name,
                        command,
                        properties=properties,
                        input_=json.dumps(request_payload),
                    )
                except subprocess.CalledProcessError as e:
                    logger.error(
                        self._prefix_message(
                            f"""Call failed with RC {e.returncode}

Stdout: {e.stdout}
Stderr: {e.stderr}
"""
                        )
                    )

                    raise RpcCallFailedError(
                        rc=e.returncode, stdout=e.stdout, stderr=e.stderr
                    ) from e

                with open(response_file, "r") as f:
                    result_json = json.loads(f.read())

                os.unlink(response_file)

                result = response_model(**result_json)

                logger.info(self._prefix_message("Called RPC handler"))
            else:
                logger.info(self._prefix_message("Mocking RPC response..."))

                response_model = get_exchange_handler_class_response_model(self.handler)

                try:
                    from cyberfusion.RabbitMQConsumer.polyfactory import PydanticFactory
                except ImportError:
                    raise RuntimeError(
                        "Polyfactory not installed, can't mock RPC response"
                    )

                factory = PydanticFactory.create_factory(response_model)

                result = factory.build()

                logger.info(self._prefix_message("Mocked RPC response"))

            if not isinstance(result, RPCResponseBase):
                raise ValueError("RPC response must be of type RPCResponse")

            self._publish(body=result)
        except Exception:
            # Uncaught exceptions raised in threads are not propagated, so they
            # are not visible to the main thread. Therefore, any unhandled exception
            # is logged here.

            logger.exception(self._prefix_message("Unhandled exception occurred"))

            # Send RPC response

            self._publish(
                body=RESPONSE_UNEXPECTED_ERROR,
                traceback=traceback.format_exc(),
            )
        finally:
            # Release the lock before acknowledgement. If acknowledgement fails and
            # the message is redelivered, the lock is already released, preventing
            # race conditions.

            self._release_lock()
            self._acknowledge()

    def _prefix_message(self, message: str) -> str:
        """Get prefix for logs about the RPC request being processed."""
        return f"[{self.method.exchange}] [{self.properties.correlation_id}] {message}"

    def _acquire_lock(self) -> None:
        """Acquire lock."""
        logger.info(self._prefix_message("Acquiring lock..."))

        self.lock.acquire()

        logger.info(self._prefix_message("Acquired lock"))

    def _release_lock(self) -> None:
        """Release lock."""
        logger.info(self._prefix_message("Releasing lock..."))

        self.lock.release()

        logger.info(self._prefix_message("Released lock"))

    def _publish(
        self, *, body: RPCResponseBase, traceback: Optional[str] = None
    ) -> None:
        """Publish result."""
        json_body = body.model_dump_json()

        logger.info(
            self._prefix_message(
                "Sending RPC response. Body: '%s'",
            ),
            json_body,
        )

        self.rabbitmq.connection.add_callback_threadsafe(
            functools.partial(
                self.channel.basic_publish,
                exchange=self.method.exchange,
                routing_key=self.properties.reply_to,
                properties=pika.BasicProperties(
                    correlation_id=self.properties.correlation_id,
                    content_type="application/json",
                ),
                body=json_body,
            )
        )

        if self.log_server_client and self.rpc_request_logged:
            logger.info(self._prefix_message("Shipping RPC response to log server..."))

            rpc_response_logged = self.log_server_client.log_rpc_response(
                correlation_id=self.properties.correlation_id,
                response_payload=body.model_dump(mode="json"),
                traceback=traceback,
            )

            if rpc_response_logged:
                logger.info(self._prefix_message("Shipped RPC response to log server"))
            else:
                logger.warning(
                    self._prefix_message("Failed to ship RPC response to log server")
                )

    def _acknowledge(self) -> None:
        """Acknowledge message."""
        self.rabbitmq.connection.add_callback_threadsafe(
            functools.partial(
                self.channel.basic_ack, delivery_tag=self.method.delivery_tag
            )
        )
