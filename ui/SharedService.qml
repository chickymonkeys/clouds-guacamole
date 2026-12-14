import QtQuick

// The connection to guacd that Omarchy starts once for this plugin (the manifest's service),
// shared by the widget on every screen.
Service {
  pluginDir: decodeURIComponent(String(Qt.resolvedUrl("..")).replace(/^file:\/\//, "")).replace(/\/$/, "")
}
