import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { AuthProvider } from "./auth/AuthContext";
import { AuthPage } from "./components/AuthPage";
import { MatchCentre } from "./components/MatchCentre";
import "./styles.css";

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BrowserRouter>
      <AuthProvider>
        <Routes>
          <Route element={<Navigate replace to="/match/demo" />} path="/" />
          <Route element={<MatchCentre />} path="/match/:matchId" />
          <Route element={<AuthPage />} path="/auth" />
          <Route element={<Navigate replace to="/match/demo" />} path="*" />
        </Routes>
      </AuthProvider>
    </BrowserRouter>
  </React.StrictMode>,
);
