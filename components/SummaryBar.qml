import QtQuick
import qs.Commons
import qs.Commons as Commons

// The library at a glance: how many games are in each state, and the one
// thing to do next.
Rectangle {
  id: root

  property var counts: ({ choose: 0, sync: 0, safe: 0, other: 0 })
  property var strings: null
  property string message: ""
  property string actionLabel: ""
  property string actionGlyph: ""
  property bool actionDanger: false
  property alias actionButton: action

  signal actionRequested()

  function number(n) { return Commons.I18n.formatNumber(n) }

  height: Style.space(44)
  radius: Style.cornerRadius
  color: Util.alpha(Commons.Color.popups.background, 0.90)
  border.width: 1
  border.color: Util.alpha(Commons.Color.popups.text, 0.16)

  MouseArea { anchors.fill: parent }

  Row {
    id: tally
    anchors.left: parent.left
    anchors.leftMargin: Style.space(14)
    anchors.verticalCenter: parent.verticalCenter
    spacing: Style.space(8)

    StatusBadge {
      visible: root.counts.choose > 0
      glyph: "\u{F0026}"
      tone: "urgent"
      label: root.strings ? root.strings.tn("summary.choose", root.counts.choose).arg(root.number(root.counts.choose)) : ""
    }
    StatusBadge {
      visible: root.counts.sync > 0
      glyph: "\u{F04E6}"
      tone: "accent"
      label: root.strings ? root.strings.tn("summary.sync", root.counts.sync).arg(root.number(root.counts.sync)) : ""
    }
    StatusBadge {
      glyph: "\u{F012C}"
      tone: "ok"
      label: root.strings ? root.strings.tn("summary.safe", root.counts.safe).arg(root.number(root.counts.safe)) : ""
    }
    StatusBadge {
      visible: root.counts.other > 0
      glyph: "\u{F0374}"
      tone: "muted"
      label: root.strings ? root.strings.tn("summary.other", root.counts.other).arg(root.number(root.counts.other)) : ""
    }
  }

  PlainText {
    anchors.left: tally.right
    anchors.right: action.visible ? action.left : parent.right
    anchors.leftMargin: Style.space(12)
    anchors.rightMargin: Style.space(12)
    anchors.verticalCenter: parent.verticalCenter
    horizontalAlignment: Text.AlignRight
    text: root.message
    color: Commons.Color.popups.text
    font.pixelSize: Style.font.bodySmall
    elide: Text.ElideRight
  }

  ActionButton {
    id: action
    visible: root.actionLabel !== ""
    anchors.right: parent.right
    anchors.rightMargin: Style.space(8)
    anchors.verticalCenter: parent.verticalCenter
    primary: true
    danger: root.actionDanger
    iconText: root.actionGlyph
    text: root.actionLabel
    onClicked: root.actionRequested()
  }
}
