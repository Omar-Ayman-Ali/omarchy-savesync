import QtQuick
import Quickshell
import Quickshell.Wayland
import qs.Commons
import qs.Commons as Commons
import qs.Ui as Ui
import "Model.js" as Model
import "components"

Item {
  id: root

  property string omarchyPath: Quickshell.env("OMARCHY_PATH") || ""
  property var shell: null
  property var manifest: null
  property var service: null

  property bool opened: false
  property string filterKey: "all" // "all" | "needs_sync" | "installed"
  property string searchText: ""
  property bool searchFocused: false
  property int selectedIndex: 0

  property var conflictGame: null
  property var restoreGame: null
  property bool manualModalOpen: false
  property bool rebootModalOpen: false

  readonly property string pluginId: manifest && manifest.id ? String(manifest.id) : "arslan.savesync"
  readonly property bool anyModalOpen: conflictGame !== null || restoreGame !== null || manualModalOpen || rebootModalOpen

  readonly property var allGames: service && Array.isArray(service.games) ? service.games : []
  readonly property var filteredGames: Model.attentionFirst(Model.filterGames(allGames, filterKey, searchText))
  readonly property var counts: Model.summarizeGames(allGames)
  readonly property var firstToChoose: {
    for (var i = 0; i < allGames.length; i++) {
      if (Model.attentionGroup(allGames[i].statusKey) === "choose") return allGames[i]
    }
    return null
  }
  // The selection follows its game when a status change reorders the grid.
  property string selectedId: ""
  onSelectedIndexChanged: selectedId = currentGame() ? String(currentGame().id) : ""
  readonly property var driveObj: service ? service.drive : Model.defaultDrive()
  readonly property var drivePres: Model.drivePresentation(driveObj)
  readonly property bool driveWritable: service ? service.driveWritable : false
  readonly property bool driveHasError: service ? service.driveHasError : false
  readonly property bool canSyncNow: service !== null && !isBusy && driveWritable && !driveHasError
  readonly property bool showRebootButton: service !== null && service.rebootToWindowsAvailable
  readonly property bool isBusy: service ? service.busy : false
  readonly property bool isLoading: service ? service.loading : false

  readonly property bool darkTheme: Model.isDarkColor(String(Commons.Color.background))
  readonly property color textPrimary: Model.pickReadableText(String(Commons.Color.background), String(Commons.Color.foreground))
  readonly property color textSecondary: Util.mix(textPrimary, Commons.Color.background, 0.08)
  readonly property color textMuted: Util.mix(textPrimary, Commons.Color.background, 0.12)

  readonly property string errorBannerText: {
    if (!service) return ""
    var key = service.lastErrorKey || ""
    var detail = service.lastErrorDetail || ""
    if (key) {
      var translated = strings.t(key)
      if (detail && translated.indexOf("%1") !== -1) return translated.arg(detail)
      return translated
    }
    return detail
  }

  readonly property string actionBannerText: {
    if (!service) return ""
    var key = service.bannerKey || ""
    var args = Array.isArray(service.bannerArgs) ? service.bannerArgs : []
    var count = typeof service.bannerCount === "number" ? service.bannerCount : -1
    var detail = service.bannerDetail || ""
    if (key) {
      var txt = count >= 0 ? strings.tn(key, count) : strings.t(key)
      for (var i = 0; i < args.length; i++) {
        var val = args[i]
        var num = Number(val)
        var formatted = (val !== "" && isFinite(num) && /^\d+$/.test(String(val)))
          ? Commons.I18n.formatNumber(num)
          : String(val)
        txt = txt.arg(formatted)
      }
      return txt
    }
    return detail
  }

  readonly property string actionTone: service ? service.bannerTone : "info"

  Connections {
    target: root.service
    function onManualAddSucceeded() {
      root.manualModalOpen = false
      Qt.callLater(function() { keyCatcher.forceActiveFocus() })
    }
    function onManualAddFailed(message) {
      if (root.manualModalOpen) {
        manualModal.errorText = message
      }
    }
  }

  function open(payloadJson) {
    root.conflictGame = null
    root.restoreGame = null
    root.manualModalOpen = false
    root.rebootModalOpen = false
    root.searchFocused = false
    root.filterKey = "all"
    root.searchText = ""
    searchField.text = ""
    root.selectedIndex = 0
    pointerGate.reset()

    var payload = null
    var raw = String(payloadJson || "").trim()
    if (raw) {
      try { payload = JSON.parse(raw) } catch (e) { payload = null }
    }

    if (root.service) {
      root.service.refreshStatus()
      if (payload && payload.confirmReboot === true && root.service.rebootToWindowsAvailable && root.service.driveWritable) {
        root.rebootModalOpen = true
      }
    }

    root.opened = true
    Qt.callLater(function() { keyCatcher.forceActiveFocus() })
  }

  function close() {
    root.conflictGame = null
    root.restoreGame = null
    root.manualModalOpen = false
    root.rebootModalOpen = false
    root.searchFocused = false
    root.opened = false
  }

  function toggle() {
    if (root.opened) root.dismissOverlay()
    else root.open("{}")
  }

  function dismissOverlay() {
    if (root.shell && typeof root.shell.hide === "function") {
      root.shell.hide(root.pluginId)
    } else {
      root.close()
    }
  }

  function clampSelection() {
    if (root.filteredGames.length === 0) {
      root.selectedIndex = 0
    } else if (root.selectedIndex >= root.filteredGames.length) {
      root.selectedIndex = root.filteredGames.length - 1
    } else if (root.selectedIndex < 0) {
      root.selectedIndex = 0
    }
  }

  onFilteredGamesChanged: {
    if (root.selectedIndex > 0 && root.selectedId !== "") {
      for (var i = 0; i < root.filteredGames.length; i++) {
        if (String(root.filteredGames[i].id) === root.selectedId) {
          root.selectedIndex = i
          return
        }
      }
    }
    clampSelection()
  }

  // Dialogs read keys through the key catcher, whatever had focus before.
  onAnyModalOpenChanged: if (anyModalOpen && !manualModalOpen) keyCatcher.forceActiveFocus()

  function chooseFilter(key) {
    root.filterKey = key
    root.selectedIndex = 0
    pointerGate.reset()
  }

  function selectCard(index, mode) {
    pointerGate.reset()
    root.selectedIndex = index
    gridView.positionViewAtIndex(index, mode === undefined ? GridView.Contain : mode)
    keyCatcher.forceActiveFocus()
  }

  function currentGame() {
    if (root.filteredGames.length === 0) return null
    if (root.selectedIndex < 0 || root.selectedIndex >= root.filteredGames.length) return null
    return root.filteredGames[root.selectedIndex]
  }

  function cycleFilter(backwards) {
    var order = ["all", "needs_sync", "installed"]
    var idx = order.indexOf(root.filterKey)
    if (idx < 0) idx = 0
    idx = backwards ? (idx + order.length - 1) % order.length : (idx + 1) % order.length
    root.filterKey = order[idx]
    root.selectedIndex = 0
    pointerGate.reset()
  }

  function triggerSyncForGame(g) {
    if (!g || !root.service || root.isBusy) return
    if (g.statusKey === "conflict" || g.statusKey === "deletion_pending") {
      root.conflictGame = g
      Qt.callLater(function() { keyCatcher.forceActiveFocus() })
      return
    }
    if (g.cloudDetected && !g.cloudSyncOverride) {
      root.service.toggleCloudSync(g.id, true)
      return
    }
    if (g.canSync) {
      root.service.syncGame(g.id)
    }
  }

  function triggerBackupsForGame(g) {
    if (!g || !root.service) return
    root.restoreGame = g
    root.service.loadBackups(g.id)
    Qt.callLater(function() { keyCatcher.forceActiveFocus() })
  }

  function triggerPlayForGame(g) {
    if (!g || !root.service || !g.canPlay || root.isBusy) return
    root.service.playGame(g.id)
  }

  function statusTextFor(statusKey) {
    var p = Model.statusPresentation(statusKey)
    return strings.t(p.key)
  }

  function handleOverlayKey(event) {
    // Delegate to open modal first
    if (root.conflictGame !== null) {
      conflictModal.handleKey(event)
      return
    }
    if (root.restoreGame !== null) {
      restoreModal.handleKey(event)
      return
    }
    if (root.rebootModalOpen) {
      rebootModal.handleKey(event)
      return
    }
    if (root.manualModalOpen) {
      if (event.key === Qt.Key_Escape && !root.isBusy) {
        root.manualModalOpen = false
        Qt.callLater(function() { keyCatcher.forceActiveFocus() })
        event.accepted = true
      }
      return
    }

    if (event.key === Qt.Key_Escape) {
      if (root.searchText !== "") {
        root.searchText = ""
        searchField.text = ""
        Qt.callLater(function() { keyCatcher.forceActiveFocus() })
      } else {
        root.dismissOverlay()
      }
      event.accepted = true
      return
    }

    // Typing in the search field stays there; F5 still rescans.
    if (root.searchFocused && event.key !== Qt.Key_F5) return

    var dir = Util.readingKey(event)
    var cols = Math.max(1, gridView.columns)
    var count = root.filteredGames.length
    var index = root.selectedIndex

    if (event.key === Qt.Key_Slash) {
      searchField.forceActiveFocus()
      event.accepted = true
    } else if (event.key === Qt.Key_F) {
      root.cycleFilter((event.modifiers & Qt.ShiftModifier) !== 0)
      keyCatcher.forceActiveFocus()
      event.accepted = true
    } else if (dir === Qt.Key_Left && count > 0) {
      root.selectCard(Math.max(0, index - 1))
      event.accepted = true
    } else if (dir === Qt.Key_Right && count > 0) {
      root.selectCard(Math.min(count - 1, index + 1))
      event.accepted = true
    } else if (event.key === Qt.Key_Up && count > 0) {
      root.selectCard(index - cols >= 0 ? index - cols : index)
      event.accepted = true
    } else if (event.key === Qt.Key_Down && count > 0) {
      root.selectCard(index + cols < count ? index + cols : count - 1)
      event.accepted = true
    } else if (event.key === Qt.Key_Home && count > 0) {
      root.selectCard(0, GridView.Beginning)
      event.accepted = true
    } else if (event.key === Qt.Key_End && count > 0) {
      root.selectCard(count - 1, GridView.End)
      event.accepted = true
    } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
      root.triggerPlayForGame(root.currentGame())
      event.accepted = true
    } else if (event.key === Qt.Key_S) {
      if (event.modifiers & Qt.ShiftModifier) {
        if (root.canSyncNow && root.service) root.service.syncAll()
      } else {
        root.triggerSyncForGame(root.currentGame())
      }
      event.accepted = true
    } else if (event.key === Qt.Key_R) {
      root.triggerBackupsForGame(root.currentGame())
      event.accepted = true
    } else if (event.key === Qt.Key_C) {
      // The keyboard form of clicking the "Cloud · On" badge.
      var g = root.currentGame()
      if (g && g.cloudDetected && g.cloudSyncOverride && !root.isBusy && root.service) {
        root.service.toggleCloudSync(g.id, false)
      }
      event.accepted = true
    } else if (event.key === Qt.Key_Delete) {
      if (gridView.currentItem) gridView.currentItem.card.requestRemove()
      event.accepted = true
    } else if (event.key === Qt.Key_A && !root.isBusy) {
      root.manualModalOpen = true
      manualModal.reset()
      event.accepted = true
    } else if (event.key === Qt.Key_F5 && !root.isBusy) {
      if (root.service) root.service.rescan(true)
      event.accepted = true
    }
  }

  Commons.Translations {
    id: strings
    directory: Qt.resolvedUrl("i18n")
  }

  Ui.PointerMoveGate {
    id: pointerGate
    referenceItem: gridView
  }

  Ui.OverlayWindow {
    id: panel
    shown: root.opened
    shownKeyboardFocus: WlrKeyboardFocus.Exclusive
    WlrLayershell.namespace: "omarchy-savesync"

    // Fullscreen scrim: theme background translucent scrim over desktop (blur rule applies behind it)
    Rectangle {
      anchors.fill: parent
      color: Util.alpha(Commons.Color.background, 0.64)
    }

    // Subtle theme-matched vertical vignette for header/footer legibility on bright wallpapers
    Rectangle {
      anchors.fill: parent
      gradient: Gradient {
        GradientStop { position: 0.0; color: Util.alpha(Commons.Color.background, 0.48) }
        GradientStop { position: 0.20; color: "transparent" }
        GradientStop { position: 0.80; color: "transparent" }
        GradientStop { position: 1.0; color: Util.alpha(Commons.Color.background, 0.56) }
      }
    }

    // Holds the keyboard for the grid and the dialogs. Keys that a focused
    // control does not use bubble up to it.
    Item {
      id: keyCatcher
      anchors.fill: parent
      focus: true
      activeFocusOnTab: true
      Keys.onPressed: function(event) {
        root.handleOverlayKey(event)
      }

    // Animated main shell container (180ms in, 120ms out, ease-out, no bounce)
    Item {
      id: container
      anchors.fill: parent
      opacity: root.opened ? 1 : 0
      scale: root.opened ? 1 : 0.97
      Behavior on opacity {
        NumberAnimation {
          duration: Style.duration(root.opened ? 180 : 120)
          easing.type: Easing.OutCubic
        }
      }
      Behavior on scale {
        NumberAnimation {
          duration: Style.duration(root.opened ? 180 : 120)
          easing.type: Easing.Bezier
          easing.bezierCurve: Style.easeOut
        }
      }

      // Click empty backdrop margin to close
      MouseArea {
        anchors.fill: parent
        enabled: !root.anyModalOpen
        onClicked: root.dismissOverlay()
      }

      Column {
        anchors.fill: parent
        anchors.leftMargin: Math.min(Style.space(48), Math.max(Style.space(18), Math.round(parent.width * 0.025)))
        anchors.rightMargin: Math.min(Style.space(48), Math.max(Style.space(18), Math.round(parent.width * 0.025)))
        anchors.topMargin: Style.space(22)
        anchors.bottomMargin: Style.space(18)
        spacing: Style.space(12)

        // -------------------- RESPONSIVE TOP HEADER BAR --------------------
        Rectangle {
          id: headerBar
          readonly property bool stacked: width < (brandRow.implicitWidth + Style.space(140) + filterRow.implicitWidth + rightGroup.implicitWidth + Style.space(76))
          width: parent.width
          height: stacked ? Style.space(96) : Style.space(56)
          radius: Style.cornerRadius
          color: Util.alpha(Commons.Color.background, 0.84)
          border.width: 1
          border.color: Util.alpha(root.textPrimary, 0.16)

          MouseArea { anchors.fill: parent } // Prevent backdrop dismiss

          Item {
            id: headerInner
            anchors.fill: parent
            anchors.leftMargin: Style.space(16)
            anchors.rightMargin: Style.space(14)
            anchors.topMargin: headerBar.stacked ? Style.space(10) : 0
            anchors.bottomMargin: headerBar.stacked ? Style.space(10) : 0

            // Left group: Logo + Search + Filter Pills
            Row {
              id: leftGroup
              anchors.left: parent.left
              anchors.top: headerBar.stacked ? parent.top : undefined
              anchors.verticalCenter: headerBar.stacked ? undefined : parent.verticalCenter
              spacing: Style.space(12)

              Row {
                id: brandRow
                anchors.verticalCenter: parent.verticalCenter
                spacing: Style.space(8)

                PlainText {
                  anchors.verticalCenter: parent.verticalCenter
                  text: "\u{F02B4}"
                  color: Commons.Color.accent
                  font.pixelSize: Style.font.display
                }

                PlainText {
                  anchors.verticalCenter: parent.verticalCenter
                  text: strings.t("app.title")
                  color: root.textPrimary
                  font.pixelSize: Style.font.heading
                  font.bold: true
                }
              }

              // Search bar (standard TextInput with visible caret, selection & clear button)
              Rectangle {
                id: searchBox
                anchors.verticalCenter: parent.verticalCenter
                readonly property real availableSearchW: headerBar.stacked
                  ? (headerInner.width - brandRow.implicitWidth - filterRow.implicitWidth - Style.space(28))
                  : (headerInner.width - brandRow.implicitWidth - filterRow.implicitWidth - rightGroup.implicitWidth - Style.space(48))
                width: Math.max(Style.space(130), Math.min(Style.space(230), availableSearchW))
                height: Style.space(32)
                radius: Style.cornerRadius
                color: Util.alpha(root.textPrimary, 0.06)
                border.width: root.searchFocused ? Math.max(2, Style.space(2)) : 1
                border.color: root.searchFocused ? Commons.Color.accent : Util.alpha(root.textPrimary, 0.28)

                MouseArea {
                  anchors.fill: parent
                  cursorShape: Qt.IBeamCursor
                  onClicked: searchField.forceActiveFocus()
                }

                PlainText {
                  id: searchGlyph
                  anchors.left: parent.left
                  anchors.leftMargin: Style.space(10)
                  anchors.verticalCenter: parent.verticalCenter
                  text: "\u{F0349}"
                  color: root.textMuted
                  font.pixelSize: Style.font.body
                }

                TextInput {
                  id: searchField
                  activeFocusOnTab: true
                  Accessible.role: Accessible.EditableText
                  Accessible.name: strings.t("header.searchPlaceholder")
                  anchors.left: searchGlyph.right
                  anchors.leftMargin: Style.space(6)
                  anchors.right: clearSearchBtn.visible ? clearSearchBtn.left : parent.right
                  anchors.rightMargin: Style.space(6)
                  anchors.top: parent.top
                  anchors.bottom: parent.bottom
                  verticalAlignment: TextInput.AlignVCenter
                  color: root.textPrimary
                  selectionColor: Util.alpha(Commons.Color.accent, 0.45)
                  selectedTextColor: root.textPrimary
                  font.family: Style.font.family
                  font.pixelSize: Style.font.bodySmall
                  maximumLength: 120
                  clip: true
                  onTextChanged: {
                    root.searchText = text
                    root.selectedIndex = 0
                  }
                  onActiveFocusChanged: root.searchFocused = activeFocus
                  Keys.onEscapePressed: {
                    text = ""
                    Qt.callLater(function() { keyCatcher.forceActiveFocus() })
                  }
                  Keys.onReturnPressed: Qt.callLater(function() { keyCatcher.forceActiveFocus() })
                  Keys.onEnterPressed: Qt.callLater(function() { keyCatcher.forceActiveFocus() })
                  Keys.onDownPressed: Qt.callLater(function() { keyCatcher.forceActiveFocus() })
                }

                PlainText {
                  visible: searchField.text === ""
                  anchors.left: searchField.left
                  anchors.right: searchField.right
                  anchors.verticalCenter: parent.verticalCenter
                  text: strings.t("header.searchPlaceholder")
                  color: root.textMuted
                  font.pixelSize: Style.font.bodySmall
                  elide: Text.ElideRight
                }

                Rectangle {
                  id: clearSearchBtn
                  visible: searchField.text !== ""
                  anchors.right: parent.right
                  anchors.rightMargin: Style.space(6)
                  anchors.verticalCenter: parent.verticalCenter
                  width: Style.space(24)
                  height: Style.space(24)
                  radius: Style.cornerRadius
                  color: clearSearchMouse.containsMouse ? Util.alpha(root.textPrimary, 0.18) : "transparent"

                  PlainText {
                    anchors.centerIn: parent
                    text: "\u{F0156}"
                    color: root.textSecondary
                    font.pixelSize: Style.font.caption
                  }

                  MouseArea {
                    id: clearSearchMouse
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: {
                      searchField.text = ""
                      Qt.callLater(function() { keyCatcher.forceActiveFocus() })
                    }
                  }

                  Ui.PanelToolTip {
                    visible: clearSearchMouse.containsMouse
                    text: strings.t("header.clearSearch")
                  }
                }
              }

              // Filter pills
              Row {
                id: filterRow
                anchors.verticalCenter: parent.verticalCenter
                spacing: Style.space(4)

                Repeater {
                  model: [
                    { key: "all", labelKey: "filter.all" },
                    { key: "needs_sync", labelKey: "filter.needsSync" },
                    { key: "installed", labelKey: "filter.installed" }
                  ]

                  delegate: ActionButton {
                    required property var modelData
                    height: Style.space(30)
                    selected: root.filterKey === modelData.key
                    text: strings.t(modelData.labelKey) + "  "
                      + Commons.I18n.formatNumber(Model.filterGames(root.allGames, modelData.key, "").length)
                    onClicked: root.chooseFilter(modelData.key)
                  }
                }
              }
            }

            // Right group: Drive pill + Add + Refresh + SYNC ALL + optional Windows reboot
            Row {
              id: rightGroup
              anchors.right: parent.right
              anchors.bottom: headerBar.stacked ? parent.bottom : undefined
              anchors.verticalCenter: headerBar.stacked ? undefined : parent.verticalCenter
              spacing: Style.space(8)

              StatusBadge {
                anchors.verticalCenter: parent.verticalCenter
                glyph: root.drivePres.glyph
                label: strings.t(root.drivePres.key)
                tone: root.drivePres.tone
              }

              ActionButton {
                anchors.verticalCenter: parent.verticalCenter
                height: Style.space(32)
                enabled: !root.isBusy
                iconText: "\u{F0415}"
                text: strings.t("header.addGame")
                tooltipText: strings.t("header.addTooltip")
                onClicked: {
                  root.manualModalOpen = true
                  manualModal.reset()
                }
              }

              ActionButton {
                anchors.verticalCenter: parent.verticalCenter
                width: Style.space(32)
                height: Style.space(32)
                horizontalPadding: 0
                enabled: !root.isBusy
                selected: root.isLoading
                iconText: "\u{F0450}"
                iconSpinning: root.isLoading
                tooltipText: strings.t("header.refreshTooltip")
                onClicked: if (root.service) root.service.rescan(true)
              }

              ActionButton {
                anchors.verticalCenter: parent.verticalCenter
                height: Style.space(32)
                enabled: root.canSyncNow
                iconText: "\u{F04E6}"
                text: (root.service && root.service.syncing) ? strings.t("header.syncing") : strings.t("header.syncAll")
                tooltipText: strings.t("header.syncAllTooltip")
                onClicked: if (root.canSyncNow && root.service) root.service.syncAll()
              }

              ActionButton {
                visible: root.showRebootButton
                anchors.verticalCenter: parent.verticalCenter
                height: Style.space(32)
                enabled: root.canSyncNow
                iconText: "\u{F05B3}"
                text: strings.t("header.rebootWin")
                tooltipText: strings.t("header.rebootWinTooltip")
                onClicked: if (root.canSyncNow) root.rebootModalOpen = true
              }
            }
          }
        }

        // -------------------- STATUS / DRIVE / ERROR BANNER --------------------
        Rectangle {
          id: noticeBanner
          readonly property bool showDriveWarn: root.driveObj && root.driveObj.driveState !== "ready_rw" && root.driveObj.reasonText !== ""
          readonly property bool showErr: root.errorBannerText !== ""
          readonly property bool showAct: root.actionBannerText !== ""
          visible: showDriveWarn || showErr || showAct
          width: parent.width
          height: Math.max(Style.space(40), noticeText.implicitHeight + Style.space(16))
          radius: Style.cornerRadius
          readonly property string tone: {
            if (showErr || (showDriveWarn && root.driveHasError)) return "urgent"
            if (showAct) return root.actionTone
            if (showDriveWarn) return "warn"
            return "accent"
          }
          readonly property color accentTint: {
            if (tone === "urgent") return Commons.Color.urgent
            if (tone === "warn") return Commons.Color.warning
            return Commons.Color.accent
          }
          color: Util.alpha(Util.mix(Commons.Color.background, accentTint, root.darkTheme ? 0.16 : 0.12), 0.92)
          border.width: 1
          border.color: Util.alpha(accentTint, 0.58)

          MouseArea { anchors.fill: parent }

          PlainText {
            id: noticeText
            anchors.left: parent.left
            anchors.right: bannerActions.left
            anchors.verticalCenter: parent.verticalCenter
            anchors.leftMargin: Style.space(14)
            anchors.rightMargin: Style.space(10)
            wrapMode: Text.WordWrap
            color: root.textPrimary
            font.pixelSize: Style.font.bodySmall
            text: {
              if (noticeBanner.showErr) return "\u{F0026}  " + root.errorBannerText
              if (noticeBanner.showAct) return root.actionBannerText
              return root.drivePres.glyph + "  " + root.driveObj.reasonText
            }
          }

          Row {
            id: bannerActions
            anchors.right: parent.right
            anchors.rightMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(6)

            ActionButton {
              visible: noticeBanner.showErr && !root.isBusy
              anchors.verticalCenter: parent.verticalCenter
              height: Style.space(28)
              text: strings.t("action.retry")
              onClicked: if (root.service) root.service.refreshStatus()
            }

            ActionButton {
              visible: noticeBanner.showErr || noticeBanner.showAct
              anchors.verticalCenter: parent.verticalCenter
              width: Style.space(28)
              height: Style.space(28)
              horizontalPadding: 0
              bordered: false
              iconText: "\u{F0156}"
              tooltipText: strings.t("banner.dismiss")
              onClicked: {
                if (!root.service) return
                if (noticeBanner.showErr) root.service.clearError()
                else root.service.clearBanner()
              }
            }
          }
        }

        // -------------------- AT A GLANCE --------------------
        SummaryBar {
          id: summaryBar
          width: parent.width
          visible: root.allGames.length > 0
          strings: strings
          counts: root.counts
          actionDanger: root.firstToChoose !== null
          actionGlyph: root.firstToChoose !== null ? "\u{F0026}" : "\u{F04E6}"
          actionLabel: {
            if (root.firstToChoose !== null) return strings.t("next.chooseAction")
            if (root.counts.sync > 0 && root.canSyncNow) {
              return strings.tn("next.syncAction", root.counts.sync).arg(Commons.I18n.formatNumber(root.counts.sync))
            }
            return ""
          }
          message: {
            if (root.firstToChoose !== null) return strings.t("next.choose").arg(root.firstToChoose.title)
            if (root.service && root.service.syncing) return strings.t("header.syncing")
            if (!root.driveWritable || root.driveHasError) return strings.t("next.paused")
            if (root.counts.sync > 0) return strings.t("next.sync")
            return strings.t("next.none")
          }
          onActionRequested: {
            if (root.firstToChoose !== null) root.triggerSyncForGame(root.firstToChoose)
            else if (root.canSyncNow && root.service) root.service.syncAll()
          }
        }

        // -------------------- MAIN LIBRARY AREA --------------------
        Item {
          id: libraryArea
          width: parent.width
          height: parent.height - headerBar.height - legendBar.height
            - (noticeBanner.visible ? noticeBanner.height + Style.space(12) : 0)
            - (summaryBar.visible ? summaryBar.height + Style.space(12) : 0)
            - Style.space(24)

          // Loading state
          Column {
            visible: root.isLoading && root.filteredGames.length === 0
            anchors.centerIn: parent
            spacing: Style.space(10)

            PlainText {
              id: loadingSpinner
              anchors.horizontalCenter: parent.horizontalCenter
              text: "\u{F0450}"
              color: Commons.Color.accent
              font.pixelSize: Style.font.displayLarge

              RotationAnimation on rotation {
                from: 0
                to: 360
                duration: Style.duration(900)
                loops: Animation.Infinite
                running: root.isLoading && root.filteredGames.length === 0 && Style.duration(900) > 0
                onRunningChanged: if (!running) loadingSpinner.rotation = 0
              }
            }

            PlainText {
              anchors.horizontalCenter: parent.horizontalCenter
              text: strings.t("state.loading")
              color: root.textPrimary
              font.pixelSize: Style.font.title
            }
          }

          // Empty state with actionable CTA buttons
          Rectangle {
            visible: !root.isLoading && root.filteredGames.length === 0
            anchors.centerIn: parent
            width: Math.min(parent.width - Style.space(48), Style.space(480))
            height: emptyCol.implicitHeight + Style.space(44)
            radius: Style.cornerRadius
            color: Util.alpha(Commons.Color.popups.background, 0.94)
            border.width: 1
            border.color: Util.alpha(root.textPrimary, 0.18)

            MouseArea { anchors.fill: parent }

            Column {
              id: emptyCol
              anchors.centerIn: parent
              width: parent.width - Style.space(44)
              spacing: Style.space(12)

              PlainText {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "\u{F02B4}"
                color: Commons.Color.accent
                font.pixelSize: Style.font.displayLarge
              }

              PlainText {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                text: root.allGames.length === 0 ? strings.t("state.emptyTitle") : strings.t("state.emptyFilterTitle")
                color: root.textPrimary
                font.pixelSize: Style.font.heading
                font.bold: true
              }

              PlainText {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.WordWrap
                text: root.allGames.length === 0 ? strings.t("state.emptySubtitle") : strings.t("state.emptyFilterSubtitle")
                color: root.textSecondary
                font.pixelSize: Style.font.bodySmall
              }

              Row {
                anchors.horizontalCenter: parent.horizontalCenter
                spacing: Style.space(10)

                ActionButton {
                  visible: root.allGames.length > 0
                  height: Style.space(32)
                  primary: true
                  text: strings.t("empty.clearFilter")
                  onClicked: {
                    root.filterKey = "all"
                    root.searchText = ""
                    searchField.text = ""
                    root.selectedIndex = 0
                    keyCatcher.forceActiveFocus()
                  }
                }

                ActionButton {
                  visible: root.allGames.length === 0
                  height: Style.space(32)
                  primary: true
                  enabled: !root.isBusy
                  text: strings.t("empty.addGame")
                  onClicked: {
                    root.manualModalOpen = true
                    manualModal.reset()
                  }
                }

                ActionButton {
                  visible: root.allGames.length === 0
                  height: Style.space(32)
                  enabled: !root.isBusy
                  text: strings.t("empty.rescan")
                  onClicked: if (root.service) root.service.rescan(true)
                }
              }
            }
          }

          // Responsive 2..7 column game card grid (padded so the selection ring is not clipped)
          GridView {
            id: gridView
            anchors.fill: parent
            anchors.leftMargin: -Style.space(8)
            anchors.rightMargin: -Style.space(8)
            anchors.topMargin: -Style.space(8)
            anchors.bottomMargin: -Style.space(8)
            leftMargin: Style.space(8)
            rightMargin: Style.space(16)
            topMargin: Style.space(8)
            bottomMargin: Style.space(12)
            visible: root.filteredGames.length > 0
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            cacheBuffer: Style.space(480)

            readonly property real cardGap: Style.space(14)
            readonly property int columns: Math.max(2, Math.min(7, Math.floor(usableWidth / Style.space(184))))
            readonly property real usableWidth: Math.max(200, width - leftMargin - rightMargin - 2)
            readonly property real computedCellWidth: Math.floor(usableWidth / columns)
            readonly property real computedCardWidth: Math.max(Style.space(150), computedCellWidth - cardGap)
            readonly property real computedCoverHeight: Math.round(computedCardWidth * 1.30)
            readonly property real computedCardHeight: computedCoverHeight + Style.space(114)

            cellWidth: computedCellWidth
            cellHeight: computedCardHeight + cardGap
            model: root.filteredGames
            currentIndex: root.selectedIndex

            Ui.WheelScroll {
              flickable: gridView
              gate: pointerGate
              stepHeight: Style.space(52)
            }

            delegate: Item {
              id: cellItem
              required property int index
              required property var modelData
              readonly property alias card: gameCard
              width: gridView.computedCellWidth
              height: gridView.cellHeight

              GameCard {
                id: gameCard
                anchors.horizontalCenter: parent.horizontalCenter
                anchors.top: parent.top
                width: gridView.computedCardWidth
                height: gridView.computedCardHeight
                game: cellItem.modelData
                strings: strings
                pointerGate: pointerGate
                // One focus ring at a time: it leaves the grid while a control has it.
                focused: !root.anyModalOpen && root.selectedIndex === cellItem.index
                  && (keyCatcher.focus || root.searchFocused)
                busy: root.service !== null && (
                  root.service.activeGameId === cellItem.modelData.id
                  || root.service.activeGameId === "__all__"
                  || root.service.activeGameId === "__reboot__"
                )
                statusLabelText: root.statusTextFor(cellItem.modelData.statusKey)
                onCardHovered: root.selectedIndex = cellItem.index
                onCardActivated: {
                  root.selectedIndex = cellItem.index
                  if (cellItem.modelData.statusKey === "conflict" || cellItem.modelData.statusKey === "deletion_pending") {
                    root.conflictGame = cellItem.modelData
                  }
                }
                onSyncRequested: {
                  root.selectedIndex = cellItem.index
                  root.triggerSyncForGame(cellItem.modelData)
                }
                onPlayRequested: {
                  root.selectedIndex = cellItem.index
                  root.triggerPlayForGame(cellItem.modelData)
                }
                onRestoreRequested: {
                  root.selectedIndex = cellItem.index
                  root.triggerBackupsForGame(cellItem.modelData)
                }
                onCloudToggleRequested: function(enabled) {
                  root.selectedIndex = cellItem.index
                  if (root.service) root.service.toggleCloudSync(cellItem.modelData.id, enabled)
                }
                onRemoveManualRequested: {
                  root.selectedIndex = cellItem.index
                  if (root.service) root.service.removeManualGame(cellItem.modelData.id)
                }
              }
            }
          }

          // Top scroll mist when scrolled down
          Ui.EdgeMist {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: gridView.top
            height: Style.space(36)
            edge: "top"
            tint: Commons.Color.background
            visible: gridView.visible && gridView.contentY > 4
            z: 20
          }

          // Bottom scroll mist when more rows exist below
          Ui.EdgeMist {
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.bottom: gridView.bottom
            height: Style.space(42)
            edge: "bottom"
            tint: Commons.Color.background
            visible: gridView.visible && (gridView.contentY + gridView.height) < (gridView.contentHeight - 4)
            z: 20
          }

          // Subtle vertical scroll indicator
          Rectangle {
            id: scrollTrack
            readonly property bool scrollable: gridView.visible && gridView.contentHeight > gridView.height + 2
            visible: scrollable
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.bottom: parent.bottom
            anchors.topMargin: Style.space(4)
            anchors.bottomMargin: Style.space(4)
            width: Style.space(4)
            radius: Style.cornerRadius
            color: Util.alpha(root.textPrimary, 0.10)
            z: 25

            Rectangle {
              readonly property real ratio: scrollTrack.scrollable ? Math.min(1, gridView.height / gridView.contentHeight) : 1
              readonly property real maxTravel: Math.max(0, scrollTrack.height - height)
              readonly property real progress: scrollTrack.scrollable
                ? Math.max(0, Math.min(1, gridView.contentY / Math.max(1, gridView.contentHeight - gridView.height)))
                : 0
              width: parent.width
              height: Math.max(Style.space(28), Math.round(scrollTrack.height * ratio))
              y: Math.round(maxTravel * progress)
              radius: Style.cornerRadius
              color: Util.alpha(Commons.Color.accent, 0.72)
            }
          }
        }

        // -------------------- BOTTOM KEYBIND LEGEND BAR --------------------
        Rectangle {
          id: legendBar
          readonly property bool compactLegend: width < Style.space(1260)
          width: parent.width
          height: Style.space(32)
          radius: Style.cornerRadius
          color: Util.alpha(Commons.Color.background, 0.84)
          border.width: 1
          border.color: Util.alpha(root.textPrimary, 0.14)

          MouseArea { anchors.fill: parent }

          Item {
            anchors.fill: parent
            anchors.leftMargin: Style.space(14)
            anchors.rightMargin: Style.space(14)

            Row {
              anchors.left: parent.left
              anchors.right: countLabel.left
              anchors.rightMargin: Style.space(12)
              anchors.verticalCenter: parent.verticalCenter
              spacing: legendBar.compactLegend ? Style.space(12) : Style.space(18)
              clip: true

              Repeater {
                model: legendBar.compactLegend ? [
                  strings.t("legend.move"),
                  strings.t("legend.play"),
                  strings.t("legend.sync"),
                  strings.t("legend.backups"),
                  strings.t("legend.search"),
                  strings.t("legend.filter"),
                  strings.t("legend.tab"),
                  strings.t("legend.close")
                ] : [
                  strings.t("legend.move"),
                  strings.t("legend.play"),
                  strings.t("legend.sync"),
                  strings.t("legend.syncAll"),
                  strings.t("legend.backups"),
                  strings.t("legend.add"),
                  strings.t("legend.remove"),
                  strings.t("legend.cloud"),
                  strings.t("legend.refresh"),
                  strings.t("legend.search"),
                  strings.t("legend.filter"),
                  strings.t("legend.tab"),
                  strings.t("legend.close")
                ]

                delegate: PlainText {
                  required property string modelData
                  text: modelData
                  color: root.textSecondary
                  font.pixelSize: Style.font.caption
                }
              }
            }

            PlainText {
              id: countLabel
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              text: strings.tn("games.count", root.filteredGames.length).arg(Commons.I18n.formatNumber(root.filteredGames.length))
              color: root.textMuted
              font.pixelSize: Style.font.caption
            }
          }
        }
      }

      // -------------------- MODALS --------------------
      ConflictModal {
        id: conflictModal
        shown: root.conflictGame !== null
        game: root.conflictGame
        strings: strings
        busy: root.isBusy
        driveWritable: root.driveWritable
        onCancelled: {
          root.conflictGame = null
          Qt.callLater(function() { keyCatcher.forceActiveFocus() })
        }
        onResolveRequested: function(side) {
          var target = root.conflictGame
          root.conflictGame = null
          if (target && root.service) root.service.resolveConflict(target.id, side)
          Qt.callLater(function() { keyCatcher.forceActiveFocus() })
        }
      }

      RestoreModal {
        id: restoreModal
        shown: root.restoreGame !== null
        game: root.restoreGame
        backups: root.service ? root.service.backupsList : []
        loading: root.service ? root.service.backupsLoading : false
        busy: root.isBusy
        driveWritable: root.driveWritable
        strings: strings
        onCancelled: {
          root.restoreGame = null
          Qt.callLater(function() { keyCatcher.forceActiveFocus() })
        }
        onRestoreRequested: function(backupId, targetSide) {
          var target = root.restoreGame
          root.restoreGame = null
          if (target && root.service) root.service.restoreBackup(target.id, backupId, targetSide)
          Qt.callLater(function() { keyCatcher.forceActiveFocus() })
        }
      }

      ManualGameModal {
        id: manualModal
        shown: root.manualModalOpen
        strings: strings
        busy: root.isBusy
        onCancelled: {
          root.manualModalOpen = false
          Qt.callLater(function() { keyCatcher.forceActiveFocus() })
        }
        onSubmitted: function(title, winPath, linPath, launchCmd) {
          if (root.service) root.service.addManualGame(title, winPath, linPath, launchCmd)
        }
      }

      RebootModal {
        id: rebootModal
        shown: root.rebootModalOpen
        strings: strings
        busy: root.isBusy
        onCancelled: {
          root.rebootModalOpen = false
          Qt.callLater(function() { keyCatcher.forceActiveFocus() })
        }
        onConfirmed: {
          root.rebootModalOpen = false
          if (root.service) root.service.syncAndRebootToWindows()
          Qt.callLater(function() { keyCatcher.forceActiveFocus() })
        }
      }
    }
    }
  }
}
