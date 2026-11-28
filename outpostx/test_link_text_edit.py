import sys

from PySide6 import QtWidgets, QtGui

from widgets.link_text_edit import LinkTextEdit
from services.desktop_services import open_url, DesktopOpenError


app = QtWidgets.QApplication(sys.argv)

editor = LinkTextEdit()
editor.setWindowTitle("#160 - LinkTextEdit Test")
editor.resize(750, 500)

font = QtGui.QFont("Consolas", 10)
font.setStyleHint(QtGui.QFont.StyleHint.Monospace)

editor.setFont(font)
editor.setAcceptRichText(False)
editor.setReadOnly(True)

test_body = """OutpostX #160 - Clickable URL Test

HTTPS:
https://www.outpostpm.org

HTTP:
http://www.outpostpm.org

Local IP address:
http://192.168.1.77

Local hostname and port:
http://localhost:8080/status

Query parameters:
https://www.google.com/search?q=Outpost+Packet+Message+Manager&num=10

Trailing punctuation:
Visit https://example.com.
Visit (https://example.com/status).
Visit https://example.com, for more information.

Multiple URLs:
https://example.com and https://www.outpostpm.org

Long URL:
https://example.com/this/is/a/very/long/url/that/should/wrap/within/the/message/editor/without/losing/its/clickable/link/functionality

Unsupported or invalid URLs:
ftp://example.com
file:///C:/Windows
www.example.com
https://
http://example.com:99999

End of test.
"""

editor.setPlainText(test_body)

# Track whether formatting causes textChanged signals.
editor.textChanged.connect(
    lambda: print("WARNING: textChanged emitted")
)

editor.set_links_enabled(True)


def on_link_clicked(url):
    print(f"LINK CLICKED: {url}")

    try:
        open_url(url)

    except DesktopOpenError as exc:
        QtWidgets.QMessageBox.warning(
            editor,
            "Open URL Failed",
            str(exc),
        )


editor.link_clicked.connect(on_link_clicked)

print("Links enabled:", editor.links_enabled())
print("Original text preserved:", editor.toPlainText() == test_body)
print("Document modified:", editor.document().isModified())

editor.show()

sys.exit(app.exec())