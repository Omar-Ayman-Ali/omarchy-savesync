import QtQuick
import qs.Commons
import qs.Commons as Commons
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
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.popups.background, 0.08)
  readonly property color textMuted: Util.mix(textPrimary, Commons.Color.popups.background, 0.12)
  readonly property color urgentFg: Util.mix(Commons.Color.urgent, textPrimary, 0.45)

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
    radius: Style.cornerRadius
    color: Commons.Color.popups.background
    Accessible.role: Accessible.Dialog
    Accessible.name: root.strings ? root.strings.t("manual.title") : ""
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

          ActionButton {
            id: mCloseButton
            anchors.verticalCenter: parent.verticalCenter
            width: Style.space(28)
            height: Style.space(28)
            horizontalPadding: 0
            bordered: false
            enabled: !root.busy
            iconText: "\u{F0156}"
            tooltipText: root.strings ? root.strings.t("action.close") : ""
            onClicked: root.cancelled()
            Keys.onEscapePressed: if (!root.busy) root.cancelled()
            KeyNavigation.tab: titleInput
            KeyNavigation.backtab: mSubmitButton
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
          radius: Style.cornerRadius
          color: Util.alpha(root.textPrimary, 0.06)
          border.width: titleInput.activeFocus ? Math.max(2, Style.space(2)) : 1
          border.color: titleInput.activeFocus ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.28)
          MouseArea { anchors.fill: parent; onClicked: titleInput.forceActiveFocus() }
          TextInput {
            id: titleInput
            activeFocusOnTab: true
            Accessible.role: Accessible.EditableText
            Accessible.name: root.strings ? root.strings.t("manual.gameTitle") : ""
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
            Keys.onBacktabPressed: mCloseButton.forceActiveFocus()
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
          radius: Style.cornerRadius
          color: Util.alpha(root.textPrimary, 0.06)
          border.width: winInput.activeFocus ? Math.max(2, Style.space(2)) : 1
          border.color: winInput.activeFocus ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.28)
          MouseArea { anchors.fill: parent; onClicked: winInput.forceActiveFocus() }
          TextInput {
            id: winInput
            activeFocusOnTab: true
            Accessible.role: Accessible.EditableText
            Accessible.name: root.strings ? root.strings.t("manual.winPath") : ""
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
          radius: Style.cornerRadius
          color: Util.alpha(root.textPrimary, 0.06)
          border.width: linInput.activeFocus ? Math.max(2, Style.space(2)) : 1
          border.color: linInput.activeFocus ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.28)
          MouseArea { anchors.fill: parent; onClicked: linInput.forceActiveFocus() }
          TextInput {
            id: linInput
            activeFocusOnTab: true
            Accessible.role: Accessible.EditableText
            Accessible.name: root.strings ? root.strings.t("manual.linPath") : ""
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
          radius: Style.cornerRadius
          color: Util.alpha(root.textPrimary, 0.06)
          border.width: launchInput.activeFocus ? Math.max(2, Style.space(2)) : 1
          border.color: launchInput.activeFocus ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.28)
          MouseArea { anchors.fill: parent; onClicked: launchInput.forceActiveFocus() }
          TextInput {
            id: launchInput
            activeFocusOnTab: true
            Accessible.role: Accessible.EditableText
            Accessible.name: root.strings ? root.strings.t("manual.launchCmd") : ""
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
            Keys.onTabPressed: mCancelButton.forceActiveFocus()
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

          ActionButton {
            id: mCancelButton
            height: Style.space(34)
            enabled: !root.busy
            text: root.strings ? root.strings.t("action.cancel") : ""
            onClicked: root.cancelled()
            Keys.onEscapePressed: if (!root.busy) root.cancelled()
            KeyNavigation.tab: mSubmitButton
            KeyNavigation.backtab: launchInput
          }

          ActionButton {
            id: mSubmitButton
            height: Style.space(34)
            primary: true
            enabled: !root.busy
            text: root.busy ? "…" : (root.strings ? root.strings.t("manual.submit") : "")
            onClicked: root.submit()
            Keys.onEscapePressed: if (!root.busy) root.cancelled()
            KeyNavigation.tab: mCloseButton
            KeyNavigation.backtab: mCancelButton
          }
        }
      }
    }
  }
}
