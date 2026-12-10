import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./styles/tokens.css";
import "./styles/app.css";
import { App } from "./App";
import { Auth0Boundary } from "./auth/Auth0Boundary";

const rootElement = document.getElementById("root");
if (!rootElement) {
  throw new Error("Root container '#root' was not found.");
}

createRoot(rootElement).render(
  <StrictMode>
    <Auth0Boundary>
      {(auth) => <App auth={auth ?? undefined} />}
    </Auth0Boundary>
  </StrictMode>,
);
