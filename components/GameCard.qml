import QtQuick
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "../Model.js" as Model

Item {
  id: root

  property var game: null
  property bool focused: false
  property bool busy: false
  property var strings: null
  property var pointerGate: null
  property string statusLabelText: ""

  signal cardActivated()
  signal cardHovered()
  signal syncRequested()
  signal playRequested()
  signal restoreRequested()
  signal cloudToggleRequested(bool enabled)
  signal removeManualRequested()

  property bool confirmingRemove: false

  // First call arms the removal, the second one does it (click or Delete key).
  function requestRemove() {
    if (!root.isManual || root.busy) return
    if (root.confirmingRemove) {
      root.confirmingRemove = false
      root.removeManualRequested()
    } else {
      root.confirmingRemove = true
    }
  }

  onFocusedChanged: if (!focused) confirmingRemove = false
  onGameChanged: confirmingRemove = false

  readonly property bool darkTheme: Model.isDarkColor(String(Commons.Color.background))
  readonly property color textPrimary: Model.pickReadableText(String(Commons.Color.background), String(Commons.Color.foreground))
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.background, 0.18)
  readonly property color urgentFg: Util.mix(Commons.Color.urgent, textPrimary, 0.45)

  readonly property string statusKey: game ? String(game.statusKey || "blocked") : "blocked"
  readonly property var presentation: Model.statusPresentation(statusKey)
  readonly property bool isConflict: statusKey === "conflict" || statusKey === "deletion_pending"
  readonly property bool isCloud: game ? (game.cloudDetected === true && !game.cloudSyncOverride) : false
  readonly property bool isCloudOverride: game ? (game.cloudDetected === true && game.cloudSyncOverride === true) : false
  readonly property bool isManual: game ? game.isManual === true : false
  readonly property bool canSync: game ? game.canSync === true : false
  readonly property bool canPlay: game ? game.canPlay === true : false
  readonly property int backupCount: game ? Number(game.backupCount || 0) : 0
  readonly property real footerHeight: Style.space(114)

  readonly property string hintText: {
    if (!game) return ""
    var candidate = ""
    if (!canPlay && game.playDisabledReason) candidate = game.playDisabledReason
    else if (!canSync && statusKey !== "synced" && game.syncDisabledReason) candidate = game.syncDisabledReason
    else if (statusKey === "windows_newer" || statusKey === "omarchy_newer") {
      var n = Number(game.changedFilesCount || 0)
      if (n > 0 && root.strings) {
        candidate = root.strings.tn(statusKey === "windows_newer" ? "card.filesToOmarchy" : "card.filesToWindows", n)
          .arg(Commons.I18n.formatNumber(n))
      }
    }
    var curLabel = statusLabelText || (game ? game.statusLabel : "")
    if (candidate && candidate.toLowerCase() === curLabel.toLowerCase()) return ""
    return candidate
  }

  readonly property bool syncEnabled: !busy && (canSync || isCloud)
  // Nothing to sync means no Sync button; the status and hint say why.
  readonly property bool showSync: busy || canSync || isCloud || isConflict
  readonly property string syncButtonLabel: {
    if (busy) return "…"
    if (isConflict) return root.strings ? root.strings.t("action.resolve") : "Resolve"
    if (isCloud) return root.strings ? root.strings.t("action.enableSync") : "Enable"
    return root.strings ? root.strings.t("action.sync") : "Sync"
  }
  readonly property string playButtonLabel: root.strings ? root.strings.t("action.play") : "Play"

  z: root.focused ? 10 : 1

  Accessible.role: Accessible.ListItem
  Accessible.name: root.game ? root.game.title + ", " + (root.statusLabelText || root.game.statusLabel) : ""
  Accessible.focused: root.focused

  // Selection ring. It moves with every arrow press, so it does not animate.
  Rectangle {
    anchors.fill: parent
    anchors.margins: -Style.space(4)
    radius: Style.cornerRadius > 0 ? Style.cornerRadius + Style.space(4) : 0
    color: "transparent"
    border.width: Math.max(2, Style.space(2))
    border.color: Commons.Color.accent
    visible: root.focused
  }

  Rectangle {
    id: frame
    anchors.fill: parent
    radius: Style.cornerRadius
    clip: true
    color: Util.alpha(Commons.Color.background, 0.46)
    border.width: 1
    border.color: root.isConflict ? Commons.Color.urgent : Util.alpha(root.textPrimary, 0.20)

    MouseArea {
      anchors.fill: parent
      hoverEnabled: true
      onPositionChanged: function(mouse) {
        if (!root.pointerGate || root.pointerGate.moved(frame, mouse)) {
          root.cardHovered()
        }
      }
      onClicked: {
        root.confirmingRemove = false
        root.cardActivated()
      }
    }

    Column {
      anchors.fill: parent
      spacing: 0

      // Top cover poster fills all space above compact footer (preserves 2:3 Steam capsules)
      CoverArt {
        id: cover
        width: parent.width
        height: Math.max(Style.space(96), parent.height - root.footerHeight)
        title: root.game ? root.game.title : ""
        launcherLabel: root.game ? root.game.displayLauncher : ""
        coverKind: root.game ? root.game.coverKind : "generated"
        coverPath: root.game ? root.game.coverPath : ""
        cloudDetected: root.game ? root.game.cloudDetected === true : false
        cloudSyncOverride: root.isCloudOverride
        cloudLabel: root.strings ? root.strings.t("badge.cloud") : "Cloud"
        cloudOverrideLabel: root.strings ? root.strings.t("badge.cloudOverride") : "Cloud · On"
        cloudTooltip: root.strings
          ? (root.isCloudOverride ? root.strings.t("card.disableCloudTooltip") : root.strings.t("card.enableCloudTooltip"))
          : ""
        cornerRadius: Style.cornerRadius
        onCloudBadgeClicked: {
          if (!root.busy && root.isCloudOverride) {
            root.cloudToggleRequested(false)
          }
        }
      }

      Rectangle {
        width: parent.width
        height: parent.height - cover.height
        color: Util.alpha(Commons.Color.background, 0.94)

        Rectangle {
          anchors.top: parent.top
          anchors.left: parent.left
          anchors.right: parent.right
          height: 1
          color: Util.alpha(root.textPrimary, 0.12)
        }

        Column {
          anchors.fill: parent
          anchors.leftMargin: Style.space(8)
          anchors.rightMargin: Style.space(8)
          anchors.topMargin: Style.space(7)
          anchors.bottomMargin: Style.space(8)
          spacing: Style.space(4)

          Item {
            id: titleRow
            width: parent.width
            height: Style.space(18)
            readonly property bool hasGameIcon: root.game !== null && root.game.iconKind === "file" && root.game.iconPath !== ""
            readonly property bool showGameIcon: hasGameIcon && gameIconImg.status === Image.Ready

            Row {
              anchors.fill: parent
              spacing: Style.space(6)

              Rectangle {
                visible: titleRow.showGameIcon
                anchors.verticalCenter: parent.verticalCenter
                width: Style.space(18)
                height: Style.space(18)
                radius: Style.cornerRadius
                clip: true
                color: Util.alpha(root.textPrimary, 0.08)
                border.width: 1
                border.color: Util.alpha(root.textPrimary, 0.16)

                Image {
                  id: gameIconImg
                  anchors.fill: parent
                  anchors.margins: 1
                  source: titleRow.hasGameIcon ? Util.fileUrl(root.game.iconPath) : ""
                  asynchronous: true
                  cache: true
                  smooth: true
                  mipmap: true
                  fillMode: Image.PreserveAspectFit
                  sourceSize.width: 36
                  sourceSize.height: 36
                }
              }

              PlainText {
                id: titleText
                anchors.verticalCenter: parent.verticalCenter
                width: titleRow.showGameIcon ? (parent.width - Style.space(24)) : parent.width
                text: root.game ? root.game.title : ""
                color: root.textPrimary
                font.pixelSize: Style.font.body
                font.bold: true
                maximumLineCount: 1
                elide: Text.ElideRight
              }
            }

            MouseArea {
              id: titleHover
              anchors.fill: parent
              hoverEnabled: true
              acceptedButtons: Qt.NoButton
            }

            // The selected card shows a cut-off title in full, so keyboard
            // users can read it too.
            Ui.PanelToolTip {
              visible: root.game !== null && ((titleHover.containsMouse && (titleText.truncated || root.game.displayLauncher !== ""))
                || (root.focused && titleText.truncated))
              text: {
                if (!root.game) return ""
                if (titleText.truncated && root.game.displayLauncher) {
                  return root.game.title + " · " + root.game.displayLauncher
                }
                return titleText.truncated ? root.game.title : root.game.displayLauncher
              }
            }
          }

          StatusBadge {
            width: Math.min(implicitWidth, parent.width)
            glyph: root.presentation.glyph
            label: root.statusLabelText || (root.game ? root.game.statusLabel : "")
            tone: root.presentation.tone
          }

          // Hint on the left; backups and manual-entry removal on the right.
          Item {
            width: parent.width
            height: Style.space(20)

            PlainText {
              id: hintLabel
              anchors.left: parent.left
              anchors.right: extras.left
              anchors.rightMargin: extras.width > 0 ? Style.space(4) : 0
              anchors.verticalCenter: parent.verticalCenter
              text: root.hintText
              color: root.textSecondary
              font.pixelSize: Style.font.caption
              maximumLineCount: 1
              elide: Text.ElideRight
            }

            MouseArea {
              id: hintHover
              anchors.fill: hintLabel
              hoverEnabled: true
              acceptedButtons: Qt.NoButton
            }

            Ui.PanelToolTip {
              visible: hintLabel.truncated && root.hintText !== "" && (hintHover.containsMouse || root.focused && !titleText.truncated)
              text: root.hintText
            }

            Row {
              id: extras
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              spacing: Style.space(4)

              // Backup restore chip showing count + hover tooltip
              Rectangle {
                visible: root.backupCount > 0
                height: Style.space(20)
                width: backupPillRow.implicitWidth + Style.space(10)
                radius: Style.cornerRadius
                color: backupMouse.containsMouse ? Util.alpha(root.textPrimary, 0.18) : Util.alpha(root.textPrimary, 0.07)
                border.width: 1
                border.color: Util.alpha(root.textPrimary, 0.22)

                Row {
                  id: backupPillRow
                  anchors.centerIn: parent
                  spacing: Style.space(3)
                  PlainText {
                    anchors.verticalCenter: parent.verticalCenter
                    text: "\u{F02DA}"
                    color: root.textPrimary
                    font.pixelSize: Style.font.caption + 1
                  }
                  PlainText {
                    anchors.verticalCenter: parent.verticalCenter
                    text: Commons.I18n.formatNumber(root.backupCount)
                    color: root.textPrimary
                    font.pixelSize: Style.font.caption
                  }
                }

                MouseArea {
                  id: backupMouse
                  anchors.fill: parent
                  anchors.margins: -Style.space(3)
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.restoreRequested()
                }

                Ui.PanelToolTip {
                  visible: backupMouse.containsMouse && root.strings !== null
                  text: root.strings
                    ? root.strings.tn("card.backupsTooltip", root.backupCount).arg(Commons.I18n.formatNumber(root.backupCount))
                    : ""
                }
              }

              // Inline remove action for manually added games (2-step confirm)
              Rectangle {
                visible: root.isManual
                height: Style.space(20)
                width: removeRow.implicitWidth + Style.space(10)
                radius: Style.cornerRadius
                color: root.confirmingRemove
                  ? Util.alpha(Commons.Color.urgent, 0.28)
                  : (removeMouse.containsMouse ? Util.alpha(Commons.Color.urgent, 0.18) : Util.alpha(root.textPrimary, 0.07))
                border.width: 1
                border.color: (root.confirmingRemove || removeMouse.containsMouse)
                  ? Commons.Color.urgent
                  : Util.alpha(root.textPrimary, 0.22)

                Row {
                  id: removeRow
                  anchors.centerIn: parent
                  spacing: Style.space(3)
                  PlainText {
                    anchors.verticalCenter: parent.verticalCenter
                    text: "\u{F01B4}"
                    color: (root.confirmingRemove || removeMouse.containsMouse) ? root.urgentFg : root.textPrimary
                    font.pixelSize: Style.font.caption + 1
                  }
                  PlainText {
                    visible: root.confirmingRemove
                    anchors.verticalCenter: parent.verticalCenter
                    text: root.strings ? root.strings.t("card.removeManualConfirm") : "Remove?"
                    color: root.urgentFg
                    font.pixelSize: Style.font.caption
                    font.bold: true
                  }
                }

                MouseArea {
                  id: removeMouse
                  anchors.fill: parent
                  anchors.margins: -Style.space(3)
                  hoverEnabled: true
                  enabled: !root.busy
                  cursorShape: root.busy ? Qt.ArrowCursor : Qt.PointingHandCursor
                  onClicked: root.requestRemove()
                }

                Ui.PanelToolTip {
                  visible: removeMouse.containsMouse && root.strings !== null
                  text: root.strings ? root.strings.t("card.removeManualTooltip") : ""
                }
              }
            }
          }

          // Bottom action row. The filled button is the thing that needs doing.
          // Keyboard users act on the selected card with Enter, S and R.
          Row {
            id: actionRow
            width: parent.width
            spacing: Style.space(6)

            readonly property real halfWidth: Math.floor((width - spacing) / 2)

            ActionButton {
              visible: root.showSync
              width: actionRow.halfWidth
              height: Style.space(28)
              activeFocusOnTab: false
              horizontalPadding: Style.space(4)
              enabled: root.syncEnabled
              primary: root.syncEnabled && !root.isCloud
              danger: root.isConflict
              iconText: root.isConflict ? "\u{F0026}" : "\u{F04E6}"
              text: root.syncButtonLabel
              onClicked: {
                if (root.isCloud) root.cloudToggleRequested(true)
                else root.syncRequested()
              }
            }

            ActionButton {
              width: root.showSync ? actionRow.width - actionRow.halfWidth - actionRow.spacing : actionRow.width
              height: Style.space(28)
              activeFocusOnTab: false
              horizontalPadding: Style.space(4)
              enabled: root.canPlay && !root.busy
              iconText: "\u{F040A}"
              text: root.playButtonLabel
              onClicked: root.playRequested()
            }
          }
        }
      }
    }
  }
}
