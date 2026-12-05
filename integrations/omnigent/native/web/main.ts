import { defineExtension } from "@omnigent/extension-sdk";

defineExtension({
  activate() {
    const root = document.getElementById("root");
    if (root) root.textContent = "Factory requires the native Omnigent frontend overlay.";
  },
});
