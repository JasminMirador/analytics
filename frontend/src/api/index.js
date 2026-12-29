import { createApi, fetchBaseQuery } from "@reduxjs/toolkit/query/react";
import { apiUrl } from "../config/appConfig";

export const api = createApi({
  reducerPath: "api",
  baseQuery: fetchBaseQuery({
    baseUrl: apiUrl(""),
  }),
  tagTypes: ["Camera"],
  endpoints: () => ({}),
});
