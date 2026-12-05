import React from "react";
import { NotIntegratedView } from "../components/ui/ConsolePrimitives";

export default function DigitalTicketsContent() {
  return (
    <NotIntegratedView
      moduleName="Digital Tickets"
      missingEndpoints={[
        "GET /api/admin/tickets",
        "POST /api/admin/tickets",
        "POST /api/admin/tickets/{ticket_id}/verify",
      ]}
      existingAlternative="Citizen helpline ticketing and complaint management are active under Complaints (/admin/complaints)."
    />
  );
}
