import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "../Model.js" as Model

Item {
  id: root

  property bool shown: false
  property var game: null
  property var backups: []
  property bool loading: false
  property bool busy: false
  property bool driveWritable: true
  property var strings: null
  property int selectedIndex: 0
  property string targetSide: "omarchy" // "omarchy" | "windows" | "both"

  signal restoreRequested(string backupId, string target)
  signal cancelled()

  readonly property color textPrimary: Model.pickReadableText(String(Commons.Color.popups.background), String(Commons.Color.popups.text))
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.popups.background, 0.20)
  readonly property color textMuted: Util.mix(textPrimary, Commons.Color.popups.background, 0.34)
  readonly property color accentFg: Model.pickReadableText(String(Commons.Color.accent), "#0e1116")

  function clampIndex() {
    var len = Array.isArray(root.backups) ? root.backups.length : 0
    if (len === 0) root.selectedIndex = 0
    else if (root.selectedIndex >= len) root.selectedIndex = len - 1
    else if (root.selectedIndex < 0) root.selectedIndex = 0
  }

  onShownChanged: {
    if (shown) {
      root.selectedIndex = 0
      root.targetSide = "omarchy"
    }
  }
  onGameChanged: {
    root.selectedIndex = 0
    root.targetSide = "omarchy"
  }
  onBackupsChanged: clampIndex()
  onDriveWritableChanged: {
    if (!driveWritable && root.targetSide !== "omarchy") {
      root.targetSide = "omarchy"
    }
  }

  function localizedSide(side) {
    if (!root.strings) return String(side || "")
    var s = String(side || "")
    if (s === "windows") return root.strings.t("restore.sideWindows")
    if (s === "both") return root.strings.t("restore.sideBoth")
    return root.strings.t("restore.sideOmarchy")
  }

  function localizedTrigger(trigger) {
    if (!root.strings) return String(trigger || "")
    var t = String(trigger || "")
    if (t === "login") return root.strings.t("restore.triggerLogin")
    if (t === "game-exit") return root.strings.t("restore.triggerGameExit")
    if (t === "shutdown") return root.strings.t("restore.triggerShutdown")
    return root.strings.t("restore.triggerManual")
  }

  function formatDate(iso) {
    if (!iso) return ""
    var d = new Date(iso)
    if (isNaN(d.getTime())) return String(iso)
    return d.toLocaleString(Qt.locale(Commons.I18n.formatLocale), Locale.ShortFormat)
  }

  function cycleTarget(backwards) {
    var order = root.driveWritable ? ["omarchy", "windows", "both"] : ["omarchy"]
    var idx = order.indexOf(root.targetSide)
    if (idx < 0) idx = 0
    idx = backwards ? (idx + order.length - 1) % order.length : (idx + 1) % order.length
    root.targetSide = order[idx]
  }

  function handleKey(event) {
    if (event.key === Qt.Key_Escape) {
      root.cancelled()
      event.accepted = true
    } else if (event.key === Qt.Key_Up) {
      if (root.selectedIndex > 0) {
        root.selectedIndex--
        backupList.positionViewAtIndex(root.selectedIndex, ListView.Contain)
      }
      event.accepted = true
    } else if (event.key === Qt.Key_Down) {
      if (root.selectedIndex < root.backups.length - 1) {
        root.selectedIndex++
        backupList.positionViewAtIndex(root.selectedIndex, ListView.Contain)
      }
      event.accepted = true
    } else if (event.key === Qt.Key_Tab || event.key === Qt.Key_Backtab) {
      root.cycleTarget(event.key === Qt.Key_Backtab)
      event.accepted = true
    } else if ((event.key === Qt.Key_Return || event.key === Qt.Key_Enter) && !root.busy && root.backups.length > 0) {
      var item = root.backups[root.selectedIndex]
      if (item && item.backupId) root.restoreRequested(item.backupId, root.targetSide)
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
    color: Util.alpha(Commons.Color.background, 0.68)
    MouseArea { anchors.fill: parent; onClicked: root.cancelled() }
  }

  Rectangle {
    anchors.centerIn: parent
    width: Math.min(parent.width - Style.space(48), Style.space(680))
    height: Math.min(parent.height - Style.space(64), Style.space(520))
    radius: Style.cornerRadius + 2
    color: Util.alpha(Commons.Color.popups.background, 0.96)
    border.width: 1
    border.color: Util.alpha(root.textPrimary, 0.22)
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
      id: dialogInner
      anchors.fill: parent
      anchors.margins: Style.space(22)
      spacing: Style.space(12)

      Row {
        id: headerRow
        width: parent.width
        spacing: Style.space(10)

        PlainText {
          anchors.verticalCenter: parent.verticalCenter
          text: "\u{F02DA}"
          color: Commons.Color.accent
          font.pixelSize: Style.font.heading
        }

        PlainText {
          width: parent.width - Style.space(70)
          anchors.verticalCenter: parent.verticalCenter
          text: root.strings
            ? root.strings.t("restore.title").arg(root.game ? root.game.title : "")
            : ""
          color: root.textPrimary
          font.pixelSize: Style.font.heading
          font.bold: true
          elide: Text.ElideRight
          maximumLineCount: 1
        }

        Rectangle {
          width: Style.space(28)
          height: Style.space(28)
          radius: Style.space(6)
          color: rCloseMouse.containsMouse ? Util.alpha(root.textPrimary, 0.16) : "transparent"
          PlainText { anchors.centerIn: parent; text: "\u{F0156}"; color: root.textSecondary }
          MouseArea {
            id: rCloseMouse
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.cancelled()
          }
          Ui.PanelToolTip {
            visible: rCloseMouse.containsMouse && root.strings !== null
            text: root.strings ? root.strings.t("action.close") : ""
          }
        }
      }

      // Target OS selector
      Row {
        id: targetRow
        width: parent.width
        spacing: Style.space(8)

        PlainText {
          anchors.verticalCenter: parent.verticalCenter
          text: root.strings ? root.strings.t("restore.target") : ""
          color: root.textSecondary
          font.pixelSize: Style.font.bodySmall
        }

        Repeater {
          model: [
            { id: "omarchy", labelKey: "restore.targetOmarchy", needsWinWrite: false },
            { id: "windows", labelKey: "restore.targetWindows", needsWinWrite: true },
            { id: "both", labelKey: "restore.targetBoth", needsWinWrite: true }
          ]
          delegate: Rectangle {
            id: tgtPill
            required property var modelData
            readonly property bool pillEnabled: !modelData.needsWinWrite || root.driveWritable
            readonly property bool active: root.targetSide === modelData.id
            height: Style.space(26)
            width: tLabel.implicitWidth + Style.space(18)
            radius: height / 2
            color: {
              if (!pillEnabled) return Util.alpha(root.textPrimary, 0.04)
              if (active) return Commons.Color.accent
              return tgtMouse.containsMouse ? Util.alpha(root.textPrimary, 0.16) : Util.alpha(root.textPrimary, 0.09)
            }
            border.width: active ? 0 : 1
            border.color: Util.alpha(root.textPrimary, pillEnabled ? 0.20 : 0.10)
            PlainText {
              id: tLabel
              anchors.centerIn: parent
              text: root.strings ? root.strings.t(tgtPill.modelData.labelKey) : tgtPill.modelData.id
              color: tgtPill.active ? root.accentFg : (tgtPill.pillEnabled ? root.textPrimary : root.textMuted)
              font.pixelSize: Style.font.caption
              font.bold: tgtPill.active
            }
            MouseArea {
              id: tgtMouse
              anchors.fill: parent
              hoverEnabled: true
              enabled: tgtPill.pillEnabled
              cursorShape: tgtPill.pillEnabled ? Qt.PointingHandCursor : Qt.ArrowCursor
              onClicked: root.targetSide = tgtPill.modelData.id
            }
          }
        }
      }

      // Backups list (height computed dynamically so footer never clips)
      Rectangle {
        width: parent.width
        height: Math.max(Style.space(120), dialogInner.height - headerRow.height - targetRow.height - footerRow.height - Style.space(36))
        radius: Style.cornerRadius
        color: Util.alpha(root.textPrimary, 0.04)
        border.width: 1
        border.color: Util.alpha(root.textPrimary, 0.12)
        clip: true

        PlainText {
          visible: root.loading
          anchors.centerIn: parent
          text: root.strings ? root.strings.t("restore.loading") : ""
          color: root.textSecondary
        }

        PlainText {
          visible: !root.loading && root.backups.length === 0
          anchors.centerIn: parent
          width: parent.width - Style.space(36)
          horizontalAlignment: Text.AlignHCenter
          wrapMode: Text.WordWrap
          text: root.strings ? root.strings.t("restore.empty") : ""
          color: root.textMuted
        }

        ListView {
          id: backupList
          anchors.fill: parent
          anchors.margins: Style.space(8)
          visible: !root.loading && root.backups.length > 0
          model: root.backups
          spacing: Style.space(6)
          currentIndex: root.selectedIndex
          boundsBehavior: Flickable.StopAtBounds

          delegate: Rectangle {
            id: rowItem
            required property int index
            required property var modelData
            readonly property bool selected: root.selectedIndex === index

            width: backupList.width
            height: Style.space(52)
            radius: Math.max(4, Style.cornerRadius - 2)
            color: selected
              ? Util.alpha(Commons.Color.accent, 0.18)
              : (rowMouse.containsMouse ? Util.alpha(root.textPrimary, 0.10) : Util.alpha(root.textPrimary, 0.05))
            border.width: selected ? 1 : 0
            border.color: Commons.Color.accent

            Column {
              anchors.verticalCenter: parent.verticalCenter
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.margins: Style.space(12)
              spacing: Style.space(2)

              PlainText {
                text: root.formatDate(rowItem.modelData.createdAt)
                  + "  ·  " + root.localizedSide(rowItem.modelData.targetSide)
                  + " (" + root.localizedTrigger(rowItem.modelData.trigger) + ")"
                color: root.textPrimary
                font.pixelSize: Style.font.bodySmall
                font.bold: true
                elide: Text.ElideRight
                width: parent.width
              }

              PlainText {
                text: (root.strings
                  ? root.strings.tn("files.count", rowItem.modelData.totalFiles).arg(Commons.I18n.formatNumber(rowItem.modelData.totalFiles))
                  : (rowItem.modelData.totalFiles + " files")) + "  ·  " + Model.formatBytes(rowItem.modelData.totalBytes)
                color: root.textSecondary
                font.pixelSize: Style.font.caption
              }
            }

            MouseArea {
              id: rowMouse
              anchors.fill: parent
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.selectedIndex = rowItem.index
            }
          }
        }
      }

      Row {
        id: footerRow
        width: parent.width
        spacing: Style.space(10)

        PlainText {
          width: Math.max(Style.space(120), parent.width - cancelBtn.width - restoreBtn.width - Style.space(20))
          anchors.verticalCenter: parent.verticalCenter
          text: root.strings ? root.strings.t("restore.backupNote") : ""
          color: root.textMuted
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
        }

        Rectangle {
          id: cancelBtn
          anchors.verticalCenter: parent.verticalCenter
          width: cancelLabel.implicitWidth + Style.space(24)
          height: Style.space(34)
          radius: Math.max(4, Style.cornerRadius - 2)
          color: cancelMouse.containsMouse ? Util.alpha(root.textPrimary, 0.18) : Util.alpha(root.textPrimary, 0.09)
          border.width: 1
          border.color: Util.alpha(root.textPrimary, 0.18)
          PlainText {
            id: cancelLabel
            anchors.centerIn: parent
            text: root.strings ? root.strings.t("action.cancel") : ""
            color: root.textPrimary
            font.pixelSize: Style.font.bodySmall
          }
          MouseArea {
            id: cancelMouse
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.cancelled()
          }
        }

        Rectangle {
          id: restoreBtn
          anchors.verticalCenter: parent.verticalCenter
          readonly property bool ready: !root.busy && root.backups.length > 0
          width: restoreLabel.implicitWidth + Style.space(26)
          height: Style.space(34)
          radius: Math.max(4, Style.cornerRadius - 2)
          color: ready
            ? (restoreMouse.containsMouse ? Qt.lighter(Commons.Color.accent, 1.12) : Commons.Color.accent)
            : Util.alpha(root.textPrimary, 0.07)
          PlainText {
            id: restoreLabel
            anchors.centerIn: parent
            text: root.strings ? root.strings.t("restore.action") : ""
            color: parent.ready ? root.accentFg : root.textMuted
            font.pixelSize: Style.font.bodySmall
            font.bold: true
          }
          MouseArea {
            id: restoreMouse
            anchors.fill: parent
            hoverEnabled: true
            enabled: parent.ready
            cursorShape: parent.ready ? Qt.PointingHandCursor : Qt.ArrowCursor
            onClicked: {
              var b = root.backups[root.selectedIndex]
              if (b && b.backupId) root.restoreRequested(b.backupId, root.targetSide)
            }
          }
        }
      }
    }
  }
}
