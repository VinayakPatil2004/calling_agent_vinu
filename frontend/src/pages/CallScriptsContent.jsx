import React from "react";
import { NotIntegratedView } from "../components/ui/ConsolePrimitives";

export default function CallScriptsContent() {
  return (
    <NotIntegratedView
      moduleName="Call Scripts & Prompt Studio"
      missingEndpoints={[
        "GET /api/admin/scripts",
        "POST /api/admin/scripts",
        "PATCH /api/admin/scripts/{script_id}",
      ]}
      existingAlternative="Utterance review and intent promotion are active under Query Intelligence (/admin/query-intelligence)."
    />
  );
}
