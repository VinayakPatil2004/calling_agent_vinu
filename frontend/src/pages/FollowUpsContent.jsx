import React from "react";
import { NotIntegratedView } from "../components/ui/ConsolePrimitives";

export default function FollowUpsContent() {
  return (
    <NotIntegratedView
      moduleName="Outbound Follow-Ups"
      missingEndpoints={[
        "GET /api/admin/follow-ups",
        "POST /api/admin/follow-ups",
        "POST /api/admin/follow-ups/{id}/dispatch",
      ]}
      existingAlternative="Active citizen escalations and SLA tracking are active under Complaints (/admin/complaints)."
    />
  );
}
