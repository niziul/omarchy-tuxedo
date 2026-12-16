// Completed-task row for the "Show completed tasks" section (opt-in via
// settings). Dimmed, with a done-date chip and a restore action that moves
// the task back to todo.txt. Selection/focus mirror TaskCard so the flat
// keyboard cursor reads the same in both sections.

import QtQuick
import QtQuick.Layouts
import qs.Commons
import qs.Commons as Commons
import qs.Ui

Rectangle {
  id: doneRow
  required property var modelData
  property bool selected: false
  signal restoreRequested()

  property color fg: Commons.Color.foreground
  property color dim: Qt.alpha(Commons.Color.foreground, 0.62)
  property string fontFamily: Style.font.family
  property bool hovered: false
  property bool mutationsEnabled: false

  Layout.fillWidth: true
  radius: Style.cornerRadius
  color: selected ? Qt.rgba(fg.r, fg.g, fg.b, 0.085) : Qt.rgba(fg.r, fg.g, fg.b, 0.035)
  Behavior on color { ColorAnimation { duration: 120 } }
  implicitHeight: row.implicitHeight + Style.space(4)

  HoverHandler {
    onHoveredChanged: doneRow.hovered = hovered
  }

  RowLayout {
    id: row
    anchors.left: parent.left
    anchors.right: parent.right
    anchors.verticalCenter: parent.verticalCenter
    anchors.leftMargin: Style.space(8)
    anchors.rightMargin: Style.space(8) + (restoreButton.visible ? restoreButton.width + Style.space(4) : 0)
    spacing: Style.space(8)

    Text {
      text: "\u2713"
      color: doneRow.dim
      font.family: doneRow.fontFamily
      font.pixelSize: Style.font.bodySmall
      font.bold: true
    }

    MarqueeText {
      Layout.fillWidth: true
      text: doneRow.modelData.text
      textColor: doneRow.dim
      fontFamily: doneRow.fontFamily
      fontSize: Style.font.bodySmall
      active: doneRow.selected
    }

    Chip {
      visible: String(doneRow.modelData.completed) !== ""
      label: "done " + doneRow.modelData.completed
      fg: doneRow.fg
      dim: doneRow.dim
      fontFamily: doneRow.fontFamily
    }
  }

  Button {
    id: restoreButton
    anchors.right: parent.right
    anchors.verticalCenter: parent.verticalCenter
    anchors.rightMargin: Style.space(8)
    visible: doneRow.hovered || doneRow.selected
    text: doneRow.mutationsEnabled ? "\u21A9" : "\u2197"
    tooltipText: doneRow.mutationsEnabled
      ? "Move back to todo.txt (edits files; fails closed on conflicts)"
      : "Open in tuxedo (task file edits disabled)"
    foreground: doneRow.fg
    fontFamily: doneRow.fontFamily
    fontSize: Style.font.caption
    onClicked: doneRow.restoreRequested()
  }

  // separated focus ring — floats just inside the row edge, fades in/out
  Rectangle {
    anchors.fill: parent
    anchors.margins: Style.space(3)
    radius: Math.max(0, doneRow.radius - Style.space(2))
    color: "transparent"
    border.color: Qt.alpha(Commons.Color.accent, 0.45)
    border.width: Math.max(1, Style.normalBorderWidth)
    opacity: doneRow.selected ? 1 : 0
    visible: opacity > 0

    Behavior on opacity { NumberAnimation { duration: 120 } }
  }
}
