import { createRoot } from "react-dom/client";
import App from "./App";
import { initializeNavigation } from "./routing";
import { initializeTheme } from "./theme";
import { initializeLanguage } from "./i18n";
import "./styles.css";
import "./today.css";
import "./theme.css";
import "./chat.css";

initializeTheme();
initializeNavigation();
void initializeLanguage().then(() => createRoot(document.getElementById("root")!).render(<App />));
