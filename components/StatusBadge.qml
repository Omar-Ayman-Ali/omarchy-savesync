import QtQuick
import qs.Commons
import qs.Commons as Commons

Rectangle {
  id: root

  property string glyph: ""
  property string label: ""
  property string tone: "muted"

  // Safe states stay in the text colour so that only states wanting
  // something from you carry colour. The glyph and words carry the meaning.
  readonly property color toneColor: {
    if (tone === "accent") return Commons.Color.accent
    if (tone === "warn") return Commons.Color.warning
    if (tone === "urgent") return Commons.Color.urgent
    return Commons.Color.popups.text
  }
  readonly property bool colored: tone === "accent" || tone === "warn" || tone === "urgent"
  readonly property color badgeTextColor: colored
    ? Util.mix(toneColor, Commons.Color.popups.text, 0.45)
    : (tone === "muted" ? Util.mix(Commons.Color.popups.text, Commons.Color.popups.background, 0.08) : Commons.Color.popups.text)

  implicitWidth: row.implicitWidth + Style.space(12)
  implicitHeight: Math.max(Style.space(20), row.implicitHeight + Style.space(4))
  radius: Style.cornerRadius
  color: Util.alpha(toneColor, colored ? 0.16 : 0.07)
  border.width: 1
  border.color: Util.alpha(toneColor, colored ? 0.55 : 0.22)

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
