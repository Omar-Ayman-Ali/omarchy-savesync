import QtQuick
import qs.Commons
import qs.Commons as Commons
import "../Model.js" as Model

Item {
  id: root

  property bool shown: false
  property var strings: null
  property bool busy: false
  property int selectedButton: 0 // 0 = Cancel, 1 = Confirm

  signal confirmed()
  signal cancelled()

  readonly property color textPrimary: Model.pickReadableText(String(Commons.Color.popups.background), String(Commons.Color.popups.text))
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.popups.background, 0.08)

  onShownChanged: {
    if (shown) root.selectedButton = 0
  }

  function handleKey(event) {
    if (event.key === Qt.Key_Escape) {
      root.cancelled()
      event.accepted = true
      return
    }
    var dir = Util.readingKey(event)
    if (dir === Qt.Key_Left) {
      root.selectedButton = 0
      event.accepted = true
    } else if (dir === Qt.Key_Right) {
      root.selectedButton = 1
      event.accepted = true
    } else if (event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab) {
      root.selectedButton = root.selectedButton === 0 ? 1 : 0
      event.accepted = true
    } else if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter) && !root.busy) {
      if (root.selectedButton === 1) root.confirmed()
      else root.cancelled()
      event.accepted = true
    }
  }

  anchors.fill: parent
  visible: opacity > 0.01
  opacity: shown ? 1 : 0
  Behavior on opacity {
    NumberAnimation { duration: Style.duration(root.shown ? 180 : 120); easing.type: Easing.OutCubic }
  }

  Rectangle {
    anchors.fill: parent
    color: Util.alpha(Commons.Color.background, 0.64)
    MouseArea {
      anchors.fill: parent
      onClicked: root.cancelled()
    }
  }

  Rectangle {
    anchors.centerIn: parent
    width: Math.min(parent.width - Style.space(48), Style.space(460))
    height: rebootCol.implicitHeight + Style.space(40)
    radius: Style.cornerRadius
    color: Commons.Color.popups.background
    border.width: 1
    border.color: Util.alpha(root.textPrimary, 0.22)
    Accessible.role: Accessible.Dialog
    Accessible.name: root.strings ? root.strings.t("reboot.title") : ""
    scale: root.shown ? 1 : 0.97
    Behavior on scale {
      NumberAnimation {
        duration: Style.duration(root.shown ? 180 : 120)
        easing.type: Easing.Bezier
        easing.bezierCurve: Style.easeOut
      }
    }

    MouseArea { anchors.fill: parent }

    Column {
      id: rebootCol
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.top: parent.top
      anchors.margins: Style.space(20)
      spacing: Style.space(12)

      PlainText {
        width: parent.width
        text: "\u{F05B3}  " + (root.strings ? root.strings.t("reboot.title") : "")
        color: root.textPrimary
        font.pixelSize: Style.font.heading
        font.bold: true
        wrapMode: Text.WordWrap
      }

      PlainText {
        width: parent.width
        text: root.strings ? root.strings.t("reboot.body") : ""
        color: root.textSecondary
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
      }

      Row {
        anchors.right: parent.right
        spacing: Style.space(10)

        ActionButton {
          height: Style.space(34)
          activeFocusOnTab: false
          ringed: root.selectedButton === 0
          text: root.strings ? root.strings.t("action.cancel") : ""
          onHovered: function(isHovered) { if (isHovered) root.selectedButton = 0 }
          onClicked: root.cancelled()
        }

        ActionButton {
          height: Style.space(34)
          activeFocusOnTab: false
          primary: true
          ringed: root.selectedButton === 1
          enabled: !root.busy
          text: root.strings ? root.strings.t("reboot.confirm") : ""
          onHovered: function(isHovered) { if (isHovered) root.selectedButton = 1 }
          onClicked: root.confirmed()
        }
      }
    }
  }
}
