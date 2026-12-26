import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "../Model.js" as Model

Item {
  id: root

  property bool shown: false
  property var strings: null
  property bool busy: false
  property string errorText: ""

  signal submitted(string title, string winPath, string linPath, string launchCmd)
  signal cancelled()

  readonly property bool darkTheme: Model.isDarkColor(String(Commons.Color.popups.background))
  readonly property color textPrimary: Model.pickReadableText(String(Commons.Color.popups.background), String(Commons.Color.popups.text))
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.popups.background, 0.20)
  readonly property color textMuted: Util.mix(textPrimary, Commons.Color.popups.background, 0.34)
  readonly property color accentFg: Model.pickReadableText(String(Commons.Color.accent), "#0e1116")
  readonly property color urgentFg: darkTheme ? "#f8b8bd" : "#8c1820"

  function reset() {
    titleInput.text = ""
    winInput.text = ""
    linInput.text = ""
    launchInput.text = ""
    root.errorText = ""
    Qt.callLater(function() { titleInput.forceActiveFocus() })
  }

  function submit() {
    if (root.busy) return
    var t = titleInput.text.trim()
    var wp = winInput.text.trim()
    var lp = linInput.text.trim()
    var lc = launchInput.text.trim()
    if (!t || wp.indexOf("/") !== 0 || lp.indexOf("/") !== 0) {
      root.errorText = root.strings ? root.strings.t("manual.validationError") : "Enter title and both absolute paths."
      return
    }
    root.errorText = ""
    root.submitted(t, wp, lp, lc)
  }

  anchors.fill: parent
  visible: opacity > 0.01
  opacity: shown ? 1 : 0
  Behavior on opacity {
    NumberAnimation { duration: Style.duration(root.shown ? 180 : 120); easing.type: Easing.OutCubic }
  }

  Rectangle {
    anchors.fill: parent
    color: Util.alpha(Commons.Color.background, 0.68)
    MouseArea { anchors.fill: parent; onClicked: if (!root.busy) root.cancelled() }
  }

  Rectangle {
    anchors.centerIn: parent
    width: Math.min(parent.width - Style.space(48), Style.space(600))
    height: Math.min(parent.height - Style.space(64), mCol.implicitHeight + Style.space(44))
    radius: Style.cornerRadius + 2
    color: Util.alpha(Commons.Color.popups.background, 0.96)
    border.width: 1
    border.color: Util.alpha(root.textPrimary, 0.22)
    clip: true
    scale: root.shown ? 1 : 0.97
    Behavior on scale {
      NumberAnimation {
        duration: Style.duration(root.shown ? 180 : 120)
        easing.type: Easing.Bezier
        easing.bezierCurve: Style.easeOut
      }
    }

    MouseArea { anchors.fill: parent }

    Flickable {
      id: manualScroll
      anchors.fill: parent
      anchors.margins: Style.space(22)
      contentWidth: width
      contentHeight: mCol.implicitHeight
      boundsBehavior: Flickable.StopAtBounds
      clip: true

      Column {
        id: mCol
        width: manualScroll.width
        spacing: Style.space(10)

        Row {
          width: parent.width
          spacing: Style.space(10)

          PlainText {
            width: parent.width - Style.space(38)
            anchors.verticalCenter: parent.verticalCenter
            text: root.strings ? root.strings.t("manual.title") : ""
            color: root.textPrimary
            font.pixelSize: Style.font.heading
            font.bold: true
            elide: Text.ElideRight
          }

          Rectangle {
            anchors.verticalCenter: parent.verticalCenter
            width: Style.space(28)
            height: Style.space(28)
            radius: Style.space(6)
            color: mCloseMouse.containsMouse ? Util.alpha(root.textPrimary, 0.16) : "transparent"
            PlainText { anchors.centerIn: parent; text: "\u{F0156}"; color: root.textSecondary }
            MouseArea {
              id: mCloseMouse
              anchors.fill: parent
              hoverEnabled: true
              enabled: !root.busy
              cursorShape: root.busy ? Qt.ArrowCursor : Qt.PointingHandCursor
              onClicked: root.cancelled()
            }
            Ui.PanelToolTip {
              visible: mCloseMouse.containsMouse && root.strings !== null
              text: root.strings ? root.strings.t("action.close") : ""
            }
          }
        }

        PlainText {
          width: parent.width
          text: root.strings ? root.strings.t("manual.subtitle") : ""
          color: root.textSecondary
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.WordWrap
        }

        // Title
        PlainText {
          text: root.strings ? root.strings.t("manual.gameTitle") : ""
          color: root.textPrimary
          font.pixelSize: Style.font.caption
          font.bold: true
        }
        Rectangle {
          width: parent.width
          height: Style.space(36)
          radius: Math.max(4, Style.cornerRadius - 2)
          color: Util.alpha(root.textPrimary, 0.08)
          border.width: 1
          border.color: titleInput.activeFocus ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.22)
          MouseArea { anchors.fill: parent; onClicked: titleInput.forceActiveFocus() }
          TextInput {
            id: titleInput
            anchors.fill: parent
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            verticalAlignment: TextInput.AlignVCenter
            color: root.textPrimary
            selectionColor: Util.alpha(Commons.Color.accent, 0.45)
            selectedTextColor: root.textPrimary
            font.family: Style.font.family
            font.pixelSize: Style.font.body
            maximumLength: 120
            clip: true
            Keys.onEscapePressed: if (!root.busy) root.cancelled()
            Keys.onReturnPressed: root.submit()
            Keys.onEnterPressed: root.submit()
            Keys.onTabPressed: winInput.forceActiveFocus()
            Keys.onBacktabPressed: launchInput.forceActiveFocus()
          }
          PlainText {
            visible: titleInput.text === ""
            anchors.verticalCenter: parent.verticalCenter
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            text: root.strings ? root.strings.t("manual.gameTitlePlaceholder") : ""
            color: root.textMuted
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideRight
          }
        }

        // Windows save path
        PlainText {
          text: root.strings ? root.strings.t("manual.winPath") : ""
          color: root.textPrimary
          font.pixelSize: Style.font.caption
          font.bold: true
        }
        Rectangle {
          width: parent.width
          height: Style.space(36)
          radius: Math.max(4, Style.cornerRadius - 2)
          color: Util.alpha(root.textPrimary, 0.08)
          border.width: 1
          border.color: winInput.activeFocus ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.22)
          MouseArea { anchors.fill: parent; onClicked: winInput.forceActiveFocus() }
          TextInput {
            id: winInput
            anchors.fill: parent
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            verticalAlignment: TextInput.AlignVCenter
            color: root.textPrimary
            selectionColor: Util.alpha(Commons.Color.accent, 0.45)
            selectedTextColor: root.textPrimary
            font.family: Style.font.family
            font.pixelSize: Style.font.body
            maximumLength: 512
            clip: true
            Keys.onEscapePressed: if (!root.busy) root.cancelled()
            Keys.onReturnPressed: root.submit()
            Keys.onEnterPressed: root.submit()
            Keys.onTabPressed: linInput.forceActiveFocus()
            Keys.onBacktabPressed: titleInput.forceActiveFocus()
          }
          PlainText {
            visible: winInput.text === ""
            anchors.verticalCenter: parent.verticalCenter
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            text: root.strings ? root.strings.t("manual.winPathPlaceholder") : ""
            color: root.textMuted
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideRight
          }
        }

        // Omarchy save path
        PlainText {
          text: root.strings ? root.strings.t("manual.linPath") : ""
          color: root.textPrimary
          font.pixelSize: Style.font.caption
          font.bold: true
        }
        Rectangle {
          width: parent.width
          height: Style.space(36)
          radius: Math.max(4, Style.cornerRadius - 2)
          color: Util.alpha(root.textPrimary, 0.08)
          border.width: 1
          border.color: linInput.activeFocus ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.22)
          MouseArea { anchors.fill: parent; onClicked: linInput.forceActiveFocus() }
          TextInput {
            id: linInput
            anchors.fill: parent
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            verticalAlignment: TextInput.AlignVCenter
            color: root.textPrimary
            selectionColor: Util.alpha(Commons.Color.accent, 0.45)
            selectedTextColor: root.textPrimary
            font.family: Style.font.family
            font.pixelSize: Style.font.body
            maximumLength: 512
            clip: true
            Keys.onEscapePressed: if (!root.busy) root.cancelled()
            Keys.onReturnPressed: root.submit()
            Keys.onEnterPressed: root.submit()
            Keys.onTabPressed: launchInput.forceActiveFocus()
            Keys.onBacktabPressed: winInput.forceActiveFocus()
          }
          PlainText {
            visible: linInput.text === ""
            anchors.verticalCenter: parent.verticalCenter
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            text: root.strings ? root.strings.t("manual.linPathPlaceholder") : ""
            color: root.textMuted
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideRight
          }
        }

        // Optional launch command
        PlainText {
          text: root.strings ? root.strings.t("manual.launchCmd") : ""
          color: root.textPrimary
          font.pixelSize: Style.font.caption
          font.bold: true
        }
        Rectangle {
          width: parent.width
          height: Style.space(36)
          radius: Math.max(4, Style.cornerRadius - 2)
          color: Util.alpha(root.textPrimary, 0.08)
          border.width: 1
          border.color: launchInput.activeFocus ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.22)
          MouseArea { anchors.fill: parent; onClicked: launchInput.forceActiveFocus() }
          TextInput {
            id: launchInput
            anchors.fill: parent
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            verticalAlignment: TextInput.AlignVCenter
            color: root.textPrimary
            selectionColor: Util.alpha(Commons.Color.accent, 0.45)
            selectedTextColor: root.textPrimary
            font.family: Style.font.family
            font.pixelSize: Style.font.body
            maximumLength: 512
            clip: true
            Keys.onEscapePressed: if (!root.busy) root.cancelled()
            Keys.onReturnPressed: root.submit()
            Keys.onEnterPressed: root.submit()
            Keys.onTabPressed: titleInput.forceActiveFocus()
            Keys.onBacktabPressed: linInput.forceActiveFocus()
          }
          PlainText {
            visible: launchInput.text === ""
            anchors.verticalCenter: parent.verticalCenter
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: Style.space(10)
            anchors.rightMargin: Style.space(10)
            text: root.strings ? root.strings.t("manual.launchCmdPlaceholder") : ""
            color: root.textMuted
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideRight
          }
        }

        PlainText {
          visible: root.errorText !== ""
          width: parent.width
          text: root.errorText
          color: root.urgentFg
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
        }

        Row {
          anchors.right: parent.right
          spacing: Style.space(8)

          Rectangle {
            width: mCancelLabel.implicitWidth + Style.space(24)
            height: Style.space(34)
            radius: Math.max(4, Style.cornerRadius - 2)
            color: mCancelMouse.containsMouse ? Util.alpha(root.textPrimary, 0.18) : Util.alpha(root.textPrimary, 0.09)
            border.width: 1
            border.color: Util.alpha(root.textPrimary, 0.18)
            PlainText {
              id: mCancelLabel
              anchors.centerIn: parent
              text: root.strings ? root.strings.t("action.cancel") : ""
              color: root.textPrimary
              font.pixelSize: Style.font.bodySmall
            }
            MouseArea {
              id: mCancelMouse
              anchors.fill: parent
              hoverEnabled: true
              enabled: !root.busy
              cursorShape: root.busy ? Qt.ArrowCursor : Qt.PointingHandCursor
              onClicked: root.cancelled()
            }
          }

          Rectangle {
            width: mSubmitLabel.implicitWidth + Style.space(26)
            height: Style.space(34)
            radius: Math.max(4, Style.cornerRadius - 2)
            color: !root.busy
              ? (mSubmitMouse.containsMouse ? Qt.lighter(Commons.Color.accent, 1.12) : Commons.Color.accent)
              : Util.alpha(root.textPrimary, 0.08)
            PlainText {
              id: mSubmitLabel
              anchors.centerIn: parent
              text: root.busy ? "…" : (root.strings ? root.strings.t("manual.submit") : "")
              color: !root.busy ? root.accentFg : root.textMuted
              font.pixelSize: Style.font.bodySmall
              font.bold: true
            }
            MouseArea {
              id: mSubmitMouse
              anchors.fill: parent
              hoverEnabled: true
              enabled: !root.busy
              cursorShape: root.busy ? Qt.ArrowCursor : Qt.PointingHandCursor
              onClicked: root.submit()
            }
          }
        }
      }
    }
  }
}
