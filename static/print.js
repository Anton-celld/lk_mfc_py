"use strict";
const button = document.getElementById("print-trigger");
if (button) button.addEventListener("click", () => window.print());
