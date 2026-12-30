from collections.abc import Mapping
from dataclasses import dataclass

from amqp.exceptions import AMQPError, MessageNacked  # type: ignore[import-untyped]
from celery import Celery
from kombu.messaging import Producer

from infrapulse.messaging.envelope import Envelope, Kind
from infrapulse.messaging.outbox import Failure
from infrapulse.messaging.topology import QUEUES, WORK_EXCHANGE

SOCKET_TIMEOUT = 2.0


@dataclass(frozen=True)
class Route:
    queue: str
    task: str

    def __post_init__(self) -> None:
        if self.queue not in QUEUES:
            raise ValueError("Outbox routes must use an existing work queue")


class RabbitPublisher:
    def __init__(self, app: Celery, routes: Mapping[Kind, Route]) -> None:
        self.app = app
        self.routes = dict(routes)

    def publish(self, envelope: Envelope) -> Failure | None:
        route = self.routes[envelope.work.kind]
        task_id = str(envelope.outbox_id)
        task = self.app.amqp.as_task_v2(
            task_id,
            route.task,
            args=(envelope.to_wire(),),
            argsrepr="(<outbox reference>,)",
            ignore_result=True,
        )
        returned = False

        def on_return(*_args: object) -> None:
            nonlocal returned
            returned = True

        try:
            with self.app.connection_for_write(
                transport="pyamqp",
                connect_timeout=SOCKET_TIMEOUT,
                transport_options={
                    "confirm_publish": True,
                    "read_timeout": SOCKET_TIMEOUT,
                    "write_timeout": SOCKET_TIMEOUT,
                },
            ) as connection:
                # Kombu's implicit channel connection retries once even with publish retry=False.
                # Establish this unpooled py-amqp connection exactly once.
                transport = connection.transport.establish_connection()
                try:
                    producer = Producer(  # type: ignore[no-untyped-call]
                        transport.channel(),
                        exchange=WORK_EXCHANGE,
                        auto_declare=False,
                        on_return=on_return,
                    )
                    producer.publish(  # type: ignore[no-untyped-call]
                        task.body,
                        headers=task.headers,
                        **task.properties,
                        serializer="json",
                        routing_key=route.queue,
                        delivery_mode=2,
                        mandatory=True,
                        retry=False,
                        timeout=SOCKET_TIMEOUT,
                        confirm_timeout=SOCKET_TIMEOUT,
                        message_id=task_id,
                    )
                finally:
                    transport.collect()
        except MessageNacked:
            return Failure.NACK
        except TimeoutError:
            return Failure.TIMEOUT
        except (AMQPError, OSError):
            return Failure.BROKER_ERROR
        # RabbitMQ sends Basic.Return before Basic.Ack for a mandatory unroutable publish.
        # py-amqp drains that callback while waiting for Ack/Nack on this one-message channel.
        return Failure.UNROUTABLE if returned else None
