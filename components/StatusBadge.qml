import QtQuick
import qs.Commons
import qs.Commons as Commons
import "../Model.js" as Model

Rectangle {
  id: root

  property string glyph: ""
  property string label: ""
  property string tone: "muted"

  readonly property bool darkTheme: Model.isDarkColor(String(Commons.Color.background))
  readonly property color baseText: Model.pickReadableText(String(Commons.Color.background), String(Commons.Color.foreground))

  readonly property color toneColor: {
    if (tone === "ok") return darkTheme ? "#6bcf8e" : "#1f7a43"
    if (tone === "accent") return Commons.Color.accent
    if (tone === "warn") return Commons.Color.warning
    if (tone === "urgent") return Commons.Color.urgent
    return Commons.Color.muted
  }

  readonly property color badgeTextColor: {
    if (darkTheme) {
      if (tone === "ok") return "#b8f0cb"
      if (tone === "warn") return "#f4dc9a"
      if (tone === "urgent") return "#f8b8bd"
      if (tone === "accent") return Util.luminance(Commons.Color.accent) > 0.22 ? Commons.Color.accent : "#eef2f6"
      return Util.mix(baseText, Commons.Color.background, 0.14)
    } else {
      if (tone === "ok") return "#13522b"
      if (tone === "warn") return "#6e4700"
      if (tone === "urgent") return "#8c1820"
      if (tone === "accent") return Util.luminance(Commons.Color.accent) < 0.30 ? Commons.Color.accent : "#18202c"
      return Util.mix(baseText, Commons.Color.background, 0.14)
    }
  }

  implicitWidth: row.implicitWidth + Style.space(16)
  implicitHeight: Math.max(Style.space(22), row.implicitHeight + Style.space(6))
  radius: height / 2
  color: Util.alpha(toneColor, darkTheme ? 0.18 : 0.14)
  border.width: 1
  border.color: Util.alpha(toneColor, darkTheme ? 0.45 : 0.38)

  Row {
    id: row
    anchors.centerIn: parent
    spacing: Style.space(5)

    PlainText {
      visible: root.glyph !== ""
      anchors.verticalCenter: parent.verticalCenter
      text: root.glyph
      color: root.badgeTextColor
      font.pixelSize: Style.font.caption + 1
    }

    PlainText {
      anchors.verticalCenter: parent.verticalCenter
      text: root.label
      color: root.badgeTextColor
      font.pixelSize: Style.font.caption
      font.bold: true
      maximumLineCount: 1
      elide: Text.ElideRight
    }
  }
}
