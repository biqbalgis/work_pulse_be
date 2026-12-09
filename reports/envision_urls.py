from django.urls import path
from .document_views import DocumentDetailView, LEMDocumentsView
from .envision_views import (
    EnvisionLEMReportView,
    EnvisionFieldTicketLEMFromPayloadView,
    EnvisionFieldTicketListView,
    EnvisionFieldTicketDownloadView,
    EnvisionLEMNumberCheckView,
    EnvisionLEMSearchView,
    EnvisionLEMVoidView,
    EnvisionFieldTicketEntriesView,
    EnvisionFieldTicketReviseView,
    EnvisionFieldTicketRegenerateView,
    EnvisionFieldTicketHistoryView,
    EnvisionFieldTicketDetailView,
    EnvisionLEMStatusView,
    EnvisionLEMInvoiceView,
    EnvisionCostingLEMView,
    EnvisionCostingLEMExcelView,
)
from .envision_timesheet_views import EnvisionTimesheetReportView

urlpatterns = [
    path("lem/status/",              EnvisionLEMStatusView.as_view(),  name="envision-lem-status"),
    path("lem/invoice/",             EnvisionLEMInvoiceView.as_view(), name="envision-lem-invoice"),
    path("fieldTicket_Lem/",         EnvisionLEMReportView.as_view(),  name="envision-field-ticket-lem"),
    path("fieldTicket_Lem/payload/", EnvisionFieldTicketLEMFromPayloadView.as_view(), name="envision-field-ticket-lem-payload"),
    path("costing-lem/",             EnvisionCostingLEMView.as_view(), name="envision-costing-lem"),
    path("costing-lem/excel/",       EnvisionCostingLEMExcelView.as_view(), name="envision-costing-lem-excel"),
    path("lem/number-check/",        EnvisionLEMNumberCheckView.as_view(), name="envision-lem-number-check"),
    path("lem/search/",              EnvisionLEMSearchView.as_view(),  name="envision-lem-search"),
    path("lem/list/",                EnvisionFieldTicketListView.as_view(), name="envision-field-ticket-list"),
    path("lem/download/",            EnvisionFieldTicketDownloadView.as_view(), name="envision-field-ticket-download"),
    path("lem/entries/",             EnvisionFieldTicketEntriesView.as_view(), name="envision-lem-entries"),
    path("lem/revise/",              EnvisionFieldTicketReviseView.as_view(), name="envision-lem-revise"),
    path("lem/regenerate/",          EnvisionFieldTicketRegenerateView.as_view(), name="envision-lem-regenerate"),
    path("lem/history/",             EnvisionFieldTicketHistoryView.as_view(), name="envision-lem-history"),
    path("lem/view/",                EnvisionFieldTicketDetailView.as_view(), name="envision-lem-view"),
    path("lem/void/",                EnvisionLEMVoidView.as_view(),    name="envision-lem-void"),
    path("payroll/",                 EnvisionTimesheetReportView.as_view(), name="envision-payroll"),
    # Documents kept with field tickets and invoices (S3): issued PDFs, verification documents, invoice files
    path("lem/documents/",           LEMDocumentsView.as_view(), name="envision-lem-documents"),
    path("documents/<uuid:pk>/",     DocumentDetailView.as_view(), name="envision-document"),
    path("documents/<uuid:pk>/download/", DocumentDetailView.as_view(), name="envision-document-download"),
]
