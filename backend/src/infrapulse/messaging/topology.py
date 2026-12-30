from kombu.entity import Exchange, Queue

QUEUES = ("check", "notification", "control")
DEAD_EXCHANGE = Exchange("infrapulse.dead", type="direct", durable=True)  # type: ignore[no-untyped-call]
WORK_EXCHANGE = Exchange("infrapulse.work", type="direct", durable=True)  # type: ignore[no-untyped-call]


def work_queue(name: str) -> Queue:
    return Queue(  # type: ignore[no-untyped-call]
        name,
        WORK_EXCHANGE,
        routing_key=name,
        durable=True,
        queue_arguments={
            "x-queue-type": "quorum",
            "x-delivery-limit": 3,
            "x-dead-letter-exchange": DEAD_EXCHANGE.name,
            "x-dead-letter-routing-key": name,
        },
    )


def dead_queue(name: str) -> Queue:
    return Queue(f"{name}.dead", DEAD_EXCHANGE, routing_key=name, durable=True)  # type: ignore[no-untyped-call]
