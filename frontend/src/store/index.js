import { configureStore } from "@reduxjs/toolkit";
import { api } from "../api";
import "../api/cameras";

export const store = configureStore({
  reducer: {
    [api.reducerPath]: api.reducer,
  },
  middleware: (getDefaultMiddleware) =>
    getDefaultMiddleware().concat(api.middleware),
});
