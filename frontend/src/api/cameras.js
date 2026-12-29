import { api } from ".";

export const camerasApi = api.injectEndpoints({
  endpoints: (build) => ({
    getCameras: build.query({
      query: () => ({ method: "GET", url: "/cameras" }),
      providesTags: (result) =>
        Array.isArray(result)
          ? [
              ...result.map((c) => ({ type: "Camera", id: c.id })),
              { type: "Camera", id: "LIST" },
            ]
          : [{ type: "Camera", id: "LIST" }],
    }),

    addCamera: build.mutation({
      query: (body) => ({
        method: "POST",
        url: "/cameras",
        body,
      }),
      invalidatesTags: [{ type: "Camera", id: "LIST" }],
    }),

    updateCamera: build.mutation({
      query: ({ id, ...body }) => ({
        method: "PUT",
        url: `/cameras/${id}`,
        body,
      }),
      invalidatesTags: (_res, _err, { id }) => [
        { type: "Camera", id },
        { type: "Camera", id: "LIST" },
      ],
    }),

    enableCamera: build.mutation({
      query: (id) => ({
        method: "POST",
        url: `/cameras/${id}/enable`,
      }),
      invalidatesTags: (_res, _err, id) => [
        { type: "Camera", id },
        { type: "Camera", id: "LIST" },
      ],
    }),

    disableCamera: build.mutation({
      query: (id) => ({
        method: "POST",
        url: `/cameras/${id}/disable`,
      }),
      invalidatesTags: (_res, _err, id) => [
        { type: "Camera", id },
        { type: "Camera", id: "LIST" },
      ],
    }),

    deleteCamera: build.mutation({
      query: (id) => ({
        method: "DELETE",
        url: `/cameras/${id}`,
      }),
      invalidatesTags: [{ type: "Camera", id: "LIST" }],
    }),

    startAnalytics: build.mutation({
      query: ({ id, fps = 8 }) => ({
        method: "POST",
        url: `/cameras/${id}/analytics/start?fps=${fps}`,
      }),
      invalidatesTags: (_res, _err, { id }) => [{ type: "Camera", id }, { type: "Camera", id: "LIST" }],
    }),

    stopAnalytics: build.mutation({
      query: (id) => ({
        method: "POST",
        url: `/cameras/${id}/analytics/stop`,
      }),
      invalidatesTags: (_res, _err, id) => [{ type: "Camera", id }, { type: "Camera", id: "LIST" }],
    }),

    resetAnalytics: build.mutation({
      query: (id) => ({
        method: "POST",
        url: `/cameras/${id}/analytics/reset`,
      }),
      invalidatesTags: (_res, _err, id) => [{ type: "Camera", id }, { type: "Camera", id: "LIST" }],
    }),

    updateAnalyticsFeatures: build.mutation({
      query: ({ id, ...features }) => ({
        method: "POST",
        url: `/cameras/${id}/analytics/features`,
        body: features,
      }),
      invalidatesTags: (_res, _err, { id }) => [{ type: "Camera", id }, { type: "Camera", id: "LIST" }],
    }),

    getDetections: build.query({
      query: ({ id, limit = 25 }) => ({
        method: "GET",
        url: `/cameras/${id}/detections?limit=${limit}`,
      }),
    }),
  }),
});

export const {
  useGetCamerasQuery,
  useAddCameraMutation,
  useUpdateCameraMutation,
  useEnableCameraMutation,
  useDisableCameraMutation,
  useDeleteCameraMutation,
  useStartAnalyticsMutation,
  useStopAnalyticsMutation,
  useResetAnalyticsMutation,
  useUpdateAnalyticsFeaturesMutation,
  useGetDetectionsQuery,
} = camerasApi;
