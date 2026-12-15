import os
import smtplib
from email.message import EmailMessage
from dotenv import load_dotenv

load_dotenv()


def send_mail(to, subject, body):
    smtp_email = os.getenv('SMTP_EMAIL')
    smtp_password = os.getenv('SMTP_APP_PASSWORD')

    # Always visible in the Flask terminal so you can test without real email.
    print(f'\n=== MAIL TO: {to} | SUBJECT: {subject}\n{body}\n===============================\n')

    if not smtp_email or not smtp_password:
        print('SMTP is not configured (.env) -> email NOT sent. Use the OTP / link printed above.')
        return False
    try:
        obj = smtplib.SMTP_SSL('smtp.gmail.com', 465)
        obj.login(smtp_email, smtp_password)
        msg = EmailMessage()
        msg['FROM'] = smtp_email
        msg['SUBJECT'] = subject
        msg['TO'] = to
        msg.set_content(body)
        obj.send_message(msg)
        obj.quit()
        print('Email sent')
        return True
    except Exception as e:
        print('Could not send email', str(e))
        return False
