from contextlib import contextmanager
from email.message import EmailMessage, Message
from email.utils import formataddr
from typing import Any, Dict, Optional, Union

import blinker
from jinja2 import Environment, Template
from pydantic import EmailStr

from fastapi_mail.config import ConnectionConfig
from fastapi_mail.connection import Connection
from fastapi_mail.errors import EmptyMessagesList, PydanticClassRequired
from fastapi_mail.msg import MailMsg
from fastapi_mail.schemas import MessageSchema, MessageType, MultipartSubtypeEnum


class _MailMixin:
    @contextmanager
    def record_messages(self):
        """Records all messages. Use in unit tests for example::
            with mail.record_messages() as outbox:
                response = app.test_client.get("/email-sending-view/")
                assert len(outbox) == 1
                assert outbox[0].subject == "testing"
        You must have blinker installed in order to use this feature.
        :versionadded: 0.4
        """

        if not email_dispatched:
            raise RuntimeError("blinker must be installed")

        outbox = []

        def _record(message):
            outbox.append(message)

        email_dispatched.connect(_record)

        try:
            yield outbox
        finally:
            email_dispatched.disconnect(_record)


class FastMail(_MailMixin):
    """
    FastMail builds the message from the config
    """

    def __init__(self, config: ConnectionConfig) -> None:
        self.config = config

    async def get_mail_template(
        self, env_path: Environment, template_name: str
    ) -> Template:
        return env_path.get_template(template_name)

    @staticmethod
    def check_data(data: Union[Dict[Any, Any], str, None, list[Any]]) -> Dict[Any, Any]:
        if isinstance(data, dict):
            return data
        elif isinstance(data, list):
            return {"body": data}
        else:
            raise ValueError(
                f"Unable to build template data dictionary - {type(data)}"
                "is an invalid source data type"
            )

    async def _prepare_message(
        self, message: MessageSchema, template: Optional[Template] = None
    ) -> Union[EmailMessage, Message]:
        if template and message.template_body is not None:
            rendered = await self._template_message_builder(message, template)
            message = message.model_copy(update={"template_body": rendered})
        msg = MailMsg(message)
        sender = await self._sender(message)
        return await msg._message(sender)

    async def __prepare_html_and_plain_message(
        self,
        message: MessageSchema,
        html_template: Template,
        plain_template: Template,
    ) -> Union[EmailMessage, Message]:
        template_data = self.check_data(message.template_body)
        html = html_template.render(**template_data)
        plain = plain_template.render(**template_data)

        template_body = html if message.subtype == MessageType.html else plain
        alternative_body = plain if message.subtype == MessageType.html else html
        message = message.model_copy(
            update={
                "multipart_subtype": MultipartSubtypeEnum.alternative,
                "template_body": template_body,
                "alternative_body": alternative_body,
            }
        )

        msg = MailMsg(message)
        sender = await self._sender(message)
        return await msg._message(sender)

    async def _template_message_builder(
        self, message: MessageSchema, template: Template
    ) -> str:
        if isinstance(message.template_body, list):
            return template.render({"body": message.template_body})
        else:
            template_data = self.check_data(message.template_body)
            return template.render(**template_data)

    async def _sender(self, message: MessageSchema) -> Union[EmailStr, str]:
        sender = message.from_email or self.config.MAIL_FROM
        if (from_name := message.from_name or self.config.MAIL_FROM_NAME) is not None:
            return formataddr((from_name, sender), charset="utf-8")
        return sender

    async def send_message(
        self,
        message: Union[MessageSchema, list[MessageSchema]],
        template_name: Optional[str] = None,
        html_template: Optional[str] = None,
        plain_template: Optional[str] = None,
    ) -> None:
        messages = self.__normalize_messages(message)
        prepared_messages = await self.__prepare_messages_for_sending(
            messages, template_name, html_template, plain_template
        )
        await self.__send_prepared_messages(prepared_messages)

    async def get_message(
        self,
        message: Union[MessageSchema, list[MessageSchema]],
        template_name: Optional[str] = None,
        html_template: Optional[str] = None,
        plain_template: Optional[str] = None,
    ) -> Union[EmailMessage, Message, list[Union[EmailMessage, Message]]]:
        """
        Build and return the prepared email message(s) without sending them.

        This runs the exact same preparation pipeline as ``send_message``
        (template rendering, sender resolution and MIME construction), but
        returns the resulting ``email.message.Message`` object(s) instead of
        delivering them. It lets callers sign the message (e.g. S/MIME or DKIM)
        or otherwise post-process it before sending it through their own
        transport.

        A single ``MessageSchema`` returns a single message; a list of
        ``MessageSchema`` returns a list of messages in the same order.

        See https://github.com/sabuhish/fastapi-mail/issues/234
        """
        messages = self.__normalize_messages(message)
        prepared_messages = await self.__prepare_messages_for_sending(
            messages, template_name, html_template, plain_template
        )
        if isinstance(message, list):
            return prepared_messages
        return prepared_messages[0]

    def __normalize_messages(
        self, message: Union[MessageSchema, list[MessageSchema]]
    ) -> list[MessageSchema]:
        if isinstance(message, list):
            messages = message
        else:
            if not isinstance(message, MessageSchema):
                raise PydanticClassRequired(
                    "Message schema should be provided from MessageSchema class"
                )
            messages = [message]

        if not messages:
            raise EmptyMessagesList("Messages list is empty")

        for msg in messages:
            if not isinstance(msg, MessageSchema):
                raise PydanticClassRequired(
                    "All messages must be provided from MessageSchema class"
                )

        return messages

    async def __prepare_messages_for_sending(
        self,
        messages: list[MessageSchema],
        template_name: Optional[str],
        html_template: Optional[str],
        plain_template: Optional[str],
    ) -> list[Union[EmailMessage, Message]]:
        prepared_messages: list[Union[EmailMessage, Message]] = []

        template_env: Optional[Environment] = None
        template_obj: Optional[Template] = None
        html_template_obj: Optional[Template] = None
        plain_template_obj: Optional[Template] = None

        for msg in messages:
            if self.config.TEMPLATE_FOLDER and (
                template_name or (html_template and plain_template)
            ):
                if template_name:
                    if template_env is None:
                        template_env = self.config.template_engine()  # type: ignore
                    if template_obj is None:
                        template_obj = await self.get_mail_template(
                            template_env, template_name
                        )
                    prepared = await self._prepare_message(msg, template_obj)
                else:
                    if template_env is None:
                        template_env = self.config.template_engine()  # type: ignore
                    if html_template_obj is None:
                        html_template_obj = await self.get_mail_template(
                            template_env, html_template or ""
                        )
                    if plain_template_obj is None:
                        plain_template_obj = await self.get_mail_template(
                            template_env, plain_template or ""
                        )
                    prepared = await self.__prepare_html_and_plain_message(
                        msg, html_template_obj, plain_template_obj
                    )
            else:
                prepared = await self._prepare_message(msg)

            prepared_messages.append(prepared)

        return prepared_messages

    async def __send_prepared_messages(
        self, prepared_messages: list[Union[EmailMessage, Message]]
    ) -> None:
        async with Connection(self.config) as session:
            if not self.config.SUPPRESS_SEND:
                for prepared in prepared_messages:
                    await session.session.send_message(prepared)

        for prepared in prepared_messages:
            email_dispatched.send(prepared)


signals = blinker.Namespace()

email_dispatched = signals.signal(
    "email-dispatched",
    doc="""
Signal sent when an email is dispatched. This signal will also be sent
in testing mode, even though the email will not actually be sent.
""",
)
