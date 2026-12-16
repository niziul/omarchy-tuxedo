// One todo.txt task as a card. Pure presentational — no scanner, process,
// or state mutation. The host (bar panel or standalone window) injects
// theming, drives `selected`, and reacts to doneRequested().

import QtQuick
import QtQuick.Layouts
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "../Model.js" as Model

BorderSurface {
  id: card

  required property var modelData
  property bool selected: false
  signal doneRequested()

  // computed once; allDay tasks show no time even when due at 23:59 sharp
  readonly property var dueInfo: Model.relativeDue(modelData.due, modelData.allDay)

  // Cap tag chips per card. A single task line can carry thousands of
  // +projects/@contexts; one QML item per tag would stall the shared shell.
  readonly property int maxTagChips: 6
  readonly property var visibleTags: {
    var out = []
    var p = (card.modelData && card.modelData.projects) || []
    var c = (card.modelData && card.modelData.contexts) || []
    for (var i = 0; i < p.length && out.length < card.maxTagChips; i++)
      out.push({ label: "+" + p[i], tint: "#93c5fd" })
    for (var j = 0; j < c.length && out.length < card.maxTagChips; j++)
      out.push({ label: "@" + c[j], tint: "#c4b5fd" })
    return out
  }
  readonly property int hiddenTagCount: {
    var p = (card.modelData && card.modelData.projects) || []
    var c = (card.modelData && card.modelData.contexts) || []
    return Math.max(0, p.length + c.length - card.maxTagChips)
  }

  // Injected by the container so cards follow the bar's foreground.
  property color fg: Commons.Color.foreground
  property color dim: Qt.alpha(Commons.Color.foreground, 0.62)
  property string fontFamily: Style.font.family
  property color overdueColor: "#f87171"
  property color todayColor: "#4ade80"
  property bool hovered: false
  property bool mutationsEnabled: false

  Layout.fillWidth: true
  color: selected ? Qt.rgba(fg.r, fg.g, fg.b, 0.085) : Qt.rgba(fg.r, fg.g, fg.b, 0.055)
  borderSpec: Border.flat(Qt.rgba(fg.r, fg.g, fg.b, 0.08), Math.max(1, Style.normalBorderWidth))
  Behavior on color { ColorAnimation { duration: 120 } }
  radius: Style.cornerRadius
  padding: Style.space(10)
  implicitHeight: contentCol.implicitHeight + contentTopInset + contentBottomInset

  HoverHandler {
    onHoveredChanged: card.hovered = hovered
  }

  ColumnLayout {
    id: contentCol
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.top: parent.top
    anchors.bottom: parent.bottom
    anchors.topMargin: card.contentTopInset
    anchors.bottomMargin: card.contentBottomInset
    anchors.leftMargin: card.contentLeftInset
    anchors.rightMargin: card.contentRightInset
    spacing: Style.space(6)

    // top row: due time on the left, created date on the right
    RowLayout {
      spacing: Style.space(8)
      Layout.fillWidth: true

      Text {
        Layout.fillWidth: true
        text: "due " + card.dueInfo.label
        textFormat: Text.PlainText
        color: card.dueInfo.state === "overdue" ? card.overdueColor : (card.dueInfo.state === "today" ? card.todayColor : card.dim)
        font.family: card.fontFamily
        font.pixelSize: Style.font.bodySmall
        font.bold: true
      }

      Chip {
        visible: String(card.modelData.due) !== "" || String(card.modelData.created) !== ""
        label: card.hovered || card.selected
          ? "created " + card.modelData.created
          : Model.shortDue(card.modelData.due, card.modelData.allDay)
        fg: card.fg
        dim: card.dim
        fontFamily: card.fontFamily
      }
    }

    // main text — carousels through its full content on hover / selection
    MarqueeText {
      Layout.fillWidth: true
      text: card.modelData.text
      textColor: card.fg
      fontFamily: card.fontFamily
      fontSize: Style.font.body
      active: card.selected
    }

    // bottom row: schedule + tag chips on the left, done action pinned right
    Item {
      id: footerRow
      Layout.fillWidth: true
      implicitHeight: Math.max(tagFlow.implicitHeight, doneButton.implicitHeight)

      Flow {
        id: tagFlow
        anchors.left: parent.left
        anchors.top: parent.top
        anchors.right: parent.right
        // reserve the done button's width so wrapped chips never slide under it
        anchors.rightMargin: doneButton.width + Style.space(8)
        spacing: 4

        Chip {
          visible: String(card.modelData.priority) !== ""
          label: "(" + card.modelData.priority + ")"
          tint: "#fbbf24"
          tinted: true
          fg: card.fg
          dim: card.dim
          fontFamily: card.fontFamily
        }

        Repeater {
          model: card.visibleTags

          delegate: Chip {
            required property var modelData
            label: modelData.label
            tint: modelData.tint
            tinted: true
            fg: card.fg
            dim: card.dim
            fontFamily: card.fontFamily
          }
        }

        Chip {
          visible: card.hiddenTagCount > 0
          label: "+" + card.hiddenTagCount
          tint: card.dim
          tinted: true
          fg: card.fg
          dim: card.dim
          fontFamily: card.fontFamily
        }
      }

      Button {
        id: doneButton
        visible: card.hovered || card.selected
        anchors.right: parent.right
        anchors.top: parent.top
        text: card.mutationsEnabled ? "\u2713" : "\u2197"
        tooltipText: card.mutationsEnabled
          ? "Mark done (edits todo.txt/done.txt; fails closed on conflicts)"
          : "Open in tuxedo (task file edits disabled)"
        foreground: card.fg
        fontFamily: card.fontFamily
        fontSize: Style.font.body
        horizontalPadding: Style.spacing.controlPaddingX
        verticalPadding: Style.spacing.controlPaddingY
        onClicked: card.doneRequested()
      }
    }
  }

  // separated focus ring — floats just inside the card edge, fades in/out
  Rectangle {
    anchors.fill: parent
    anchors.margins: Style.space(3)
    radius: Math.max(0, card.radius - Style.space(2))
    color: "transparent"
    border.color: Qt.alpha(Commons.Color.accent, 0.45)
    border.width: Math.max(1, Style.normalBorderWidth)
    opacity: card.selected ? 1 : 0
    visible: opacity > 0

    Behavior on opacity { NumberAnimation { duration: 120 } }
  }
}
