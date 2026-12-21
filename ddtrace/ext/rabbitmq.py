PROVIDER = "rabbitmq"
PUBLISH_OP = "rabbitmq.publish"
GET_OP = "rabbitmq.get"
CONSUME_OP = "rabbitmq.consume"

EXCHANGE = "rabbitmq.exchange"
QUEUE = "rabbitmq.queue"
REDELIVERED = "rabbitmq.redelivered"
ROUTING_KEY = "rabbitmq.routing_key"
# Same tag as kombu so spans from both AMQP clients line up.
VHOST = "out.vhost"
