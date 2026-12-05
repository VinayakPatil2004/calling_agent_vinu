declare module "lucide-react" {
  import type { ComponentType, SVGProps } from "react";
  const Icons: Record<string, ComponentType<SVGProps<SVGSVGElement> & { size?: number | string; strokeWidth?: number }>>;
  export = Icons;
}

declare module "recharts" {
  const mod: Record<string, any>;
  export = mod;
}

declare module "leaflet" {
  const L: any;
  export default L;
}

declare module "leaflet/dist/leaflet.css";
declare module "*.css";
