"""Manda por correo los avisos importantes, recién cuando ya quedaron guardados en la base.

Cómo funciona:
1. Un controlador crea un aviso con Notification.send(..., email=True).
2. Al guardar (flush), este módulo anota el correo, el texto y el enlace de ese aviso.
3. Si el commit sale bien, manda los correos. Si falla (rollback), los descarta.
Así nunca llega un correo de algo que no se guardó. Si el envío falla, la acción no se cae:
el aviso igual queda en la campana y el error queda en el log.
"""
import logging
import socket
from urllib.parse import urljoin

from flask import current_app, has_request_context, request
from flask_mail import Message
from sqlalchemy import event

from teamup.extensions import db, mail
from teamup.models.notification import Notification

log = logging.getLogger(__name__)

# Segundos máximos para hablar con el servidor de correo (Flask-Mail no trae límite propio)
SMTP_TIMEOUT = 10
SUBJECT = "TeamUp · Tienes un aviso nuevo"
PENDING = "pending_emails"


def full_link(link):
    """El aviso guarda el enlace sin dominio (/projects/5); el correo necesita la dirección completa."""
    if not link:
        return None
    if has_request_context():
        return urljoin(request.host_url, link)
    return link


def render_email(name, text, url):
    """Arma el HTML del correo. No usa render_template: ese corre los context_processor
    (como el contador de la campana), que consultan la base, y después del commit no se puede."""
    template = current_app.jinja_env.get_template("email_notification.html")
    return template.render(name=name, text=text, url=url)


def collect(session, flush_context):
    """Después de guardar: anota los avisos nuevos marcados con email=True."""
    with session.no_autoflush:
        for obj in session.new:
            if isinstance(obj, Notification) and getattr(obj, "by_email", False) and obj.user and obj.user.email:
                session.info.setdefault(PENDING, []).append(
                    {"to": obj.user.email, "name": obj.user.first_name, "text": obj.text, "link": obj.link})


def discard(session, previous_transaction=None):
    """Si algo falló y se deshizo, esos correos no se mandan."""
    session.info.pop(PENDING, None)


def deliver(session):
    """El commit salió bien: se mandan los correos anotados."""
    pending = session.info.pop(PENDING, [])
    if not pending:
        return

    previous_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(SMTP_TIMEOUT)
    try:
        # Una sola conexión para todos los correos de esta acción
        with mail.connect() as connection:
            for item in pending:
                url = full_link(item["link"])
                message = Message(SUBJECT, recipients=[item["to"]])
                message.body = item["text"] + (f"\n\nÁbrelo aquí: {url}" if url else "")
                message.html = render_email(item["name"], item["text"], url)
                connection.send(message)
    except Exception:
        # El aviso ya está en la campana: un correo que no salió no debe romper la página
        log.exception("No se pudo mandar el correo de un aviso")
    finally:
        socket.setdefaulttimeout(previous_timeout)


def register_mailer(app):
    """Conecta los eventos a la sesión de la base. Se llama desde create_app()."""
    # La sesión es una sola para toda la app: si ya están conectados (otra create_app), no se repiten
    if event.contains(db.session, "after_commit", deliver):
        return
    event.listen(db.session, "after_flush", collect)
    event.listen(db.session, "after_soft_rollback", discard)
    event.listen(db.session, "after_commit", deliver)
