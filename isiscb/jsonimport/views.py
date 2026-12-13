from django.shortcuts import get_object_or_404, render, redirect
from django.contrib.admin.views.decorators import user_passes_test
from django.conf import settings
from django.core.paginator import Paginator
from django.views.decorators.http import require_POST
from django.db import transaction
from django.http import FileResponse, JsonResponse

import smart_open, tempfile, os, datetime
import logging

from jsonimport.forms import UploadJsonDataForm
from jsonimport.tasks import import_records
from jsonimport.models import ImportedACRelation, ImportedCCRelation, ImportedDataset, ImportedAuthority, ImportedCitation, ImportedAuthorityStatus, ImportedCitationStatus, ImportedPartDetails
from jsonimport.import_tasks import import_cb_records

from curation import curation_util as cutil

from isisdata.models import AsyncTask, Authority, Citation, Citation

logger = logging.getLogger(__name__)

@user_passes_test(lambda u: u.is_superuser or u.is_staff)
def import_json(request):
    
    context = {
        'curation_section': 'import',
    }

    template = 'jsonimport/import_json.html'
    return render(request, template, context)

@user_passes_test(lambda u: u.is_superuser or u.is_staff)
def create_imported_dataset(request):
    if request.method == "POST":
        tenant = cutil.get_tenant(request.user)
        dataset = ImportedDataset.objects.create(created_by=request.user, name=request.POST.get('ds-name'), owning_tenant=tenant)

        return redirect('curation:view_imported_dataset', dataset_id=dataset.pk)
    else:
        context = {
            'curation_section': 'import',
        }

        template = 'jsonimport/create_new_dataset.html'
        return render(request, template, context)

@user_passes_test(lambda u: u.is_superuser or u.is_staff)
def list_imported_datasets(request):
    tenant = cutil.get_tenant(request.user)
    datasets = ImportedDataset.objects.filter(owning_tenant=tenant).order_by('-created_on')

    context = {
        'curation_section': 'import',
        'datasets': datasets
    }

    template = 'jsonimport/list_imported_datasets.html'
    return render(request, template, context)

@user_passes_test(lambda u: u.is_superuser or u.is_staff)
def view_imported_dataset(request, dataset_id):
    if request.method == "POST":
        form = UploadJsonDataForm(request.POST, request.FILES, user=request.user)
        if form.is_valid():
            dataset = get_object_or_404(ImportedDataset, pk=dataset_id)
            if dataset.task and dataset.task.state in [AsyncTask.STATE_PENDING, AsyncTask.STATE_PROCESSING]:
                return redirect('curation:view_imported_dataset', dataset_id=dataset.pk)
            
            # we need to delete previous data
            for authority in ImportedAuthority.objects.filter(dataset=dataset_id):
                authority.linkeddata_entries.all().delete()
                for attr in authority.get_attributes():
                    attr.delete()

            for citation in ImportedCitation.objects.filter(dataset=dataset_id):
                citation.linkeddata_entries.all().delete()
                for attr in citation.get_attributes():
                    attr.delete()

            ImportedAuthority.objects.filter(dataset=dataset).delete()
            ImportedCitation.objects.filter(dataset=dataset).delete()
            ImportedAuthorityStatus.objects.filter(dataset=dataset).delete()
            ImportedCitationStatus.objects.filter(dataset=dataset).delete()

            if dataset.task:
                dataset.task.delete()
                dataset.refresh_from_db()
            
            citations_file = request.FILES['citations_file']
            authorities_file = request.FILES['authorities_file']
            citations_dataset = form.cleaned_data['citations_dataset']
            authorities_dataset = form.cleaned_data['authorities_dataset']
            _process_files(
                citations_file,
                authorities_file,
                dataset,
                request.user,
                citations_dataset.id if citations_dataset else None,
                authorities_dataset.id if authorities_dataset else None,
            )

        return redirect('curation:view_imported_dataset', dataset_id=dataset.pk)
    
    # otherwise, show details about the dataset and the authorities/citations that were imported as part of it
    tenant = cutil.get_tenant(request.user)
    dataset = ImportedDataset.objects.filter(pk=dataset_id, owning_tenant=tenant).first()
    # let's make sure we have the latest task status
    dataset.task.refresh_from_db() if dataset.task else None
    dataset.import_task.refresh_from_db() if dataset.import_task else None
    
    authorities = ImportedAuthority.objects.filter(dataset=dataset).order_by('name')
    citations = ImportedCitation.objects.filter(dataset=dataset).order_by('title')

    total_authorities = authorities.count()
    total_citations = citations.count()
    authority_error_count = authorities.filter(
        importedauthoritystatus__status=ImportedAuthorityStatus.Status.ERROR
    ).distinct().count()
    citation_error_count = citations.filter(
        importedcitationstatus__status=ImportedCitationStatus.Status.ERROR
    ).distinct().count()

    if request.GET.get("status") == "error":
        authorities = authorities.filter(importedauthoritystatus__status=ImportedAuthorityStatus.Status.ERROR)
        citations = citations.filter(importedcitationstatus__status=ImportedCitationStatus.Status.ERROR)
    elif request.GET.get("status") == "no_errors":
        authorities = authorities.exclude(importedauthoritystatus__status=ImportedAuthorityStatus.Status.ERROR).distinct()
        citations = citations.exclude(importedcitationstatus__status=ImportedCitationStatus.Status.ERROR).distinct()

    citation_paginator = Paginator(citations, 25)
    citation_page_number = request.GET.get('citation_page')
    citations_page = citation_paginator.get_page(citation_page_number)
    
    authority_paginator = Paginator(authorities, 25)
    authority_page_number = request.GET.get('authority_page')
    authorities_page = authority_paginator.get_page(authority_page_number)
     
    context = {
        'curation_section': 'import',
        'form': UploadJsonDataForm(user=request.user),
        'dataset': dataset,
        'authorities': authorities_page,
        'citations': citations_page,
        'status_filter': request.GET.get('status', ''),
        'total_citations': total_citations,
        'total_authorities': total_authorities,
        'citation_ok_count': total_citations - citation_error_count,
        'citation_error_count': citation_error_count,
        'authority_ok_count': total_authorities - authority_error_count,
        'authority_error_count': authority_error_count,
        'authority_import_status_success_count': ImportedAuthorityStatus.objects.filter(dataset=dataset, status=ImportedAuthorityStatus.Status.SUCCESS).count(),
        'authority_import_status_error': ImportedAuthorityStatus.objects.filter(dataset=dataset, status=ImportedAuthorityStatus.Status.ERROR, authority__isnull=False),
        'authority_import_status_warnings': ImportedAuthorityStatus.objects.filter(dataset=dataset, status=ImportedAuthorityStatus.Status.WARNING, authority__isnull=False),
        'citation_import_status_success_count': ImportedCitationStatus.objects.filter(dataset=dataset, status=ImportedCitationStatus.Status.SUCCESS).count(),
        'citation_import_status_error': ImportedCitationStatus.objects.filter(dataset=dataset, status=ImportedCitationStatus.Status.ERROR, citation__isnull=False),
        'citation_import_status_warnings': ImportedCitationStatus.objects.filter(dataset=dataset, status=ImportedCitationStatus.Status.WARNING, citation__isnull=False),
        'failed_citation_imports': ImportedCitationStatus.objects.filter(dataset=dataset, status=ImportedCitationStatus.Status.ERROR, citation__isnull=True),
        'failed_authority_imports': ImportedAuthorityStatus.objects.filter(dataset=dataset, status=ImportedAuthorityStatus.Status.ERROR, authority__isnull=True),
        'imported': Authority.objects.filter(json_import_dataset=dataset).exists() or Citation.objects.filter(json_import_dataset=dataset).exists(),
        'results_download_path': 'https://%s.s3.amazonaws.com/%s' % (settings.AWS_EXPORT_BUCKET_NAME, dataset.s3_results_file_path) if dataset.s3_results_file_path else None,
        'processing_results_download_path': 'https://%s.s3.amazonaws.com/%s' % (settings.AWS_EXPORT_BUCKET_NAME, dataset.s3_processing_results_file_path) if dataset.s3_processing_results_file_path else None

    }

    template = 'jsonimport/view_imported_dataset.html'
    return render(request, template, context)

@user_passes_test(lambda u: u.is_superuser or u.is_staff)
def get_upload_results(request, dataset_id):
    dataset = get_object_or_404(ImportedDataset, id=dataset_id)
    s3_path = settings.UPLOAD_BULK_CHANGE_PATH + dataset.s3_processing_results_file_path
    if not s3_path:
        return JsonResponse({'error': 'No file found'}, status=404)

    try:
        with smart_open.smart_open(s3_path, 'rb') as f:
            return FileResponse(f, as_attachment=True, filename=dataset.s3_processing_results_file_path)
    except Exception as e:
        logger.error("Error retrieving upload results file from S3: %s" % e)
        return JsonResponse({'error': 'Error retrieving file'}, status=404)

@user_passes_test(lambda u: u.is_superuser or u.is_staff)
def get_creation_results(request, dataset_id):
    dataset = get_object_or_404(ImportedDataset, id=dataset_id)
    s3_path = settings.UPLOAD_BULK_CHANGE_PATH + dataset.s3_results_file_path
    if not s3_path:
        return JsonResponse({'error': 'No file found'}, status=404)

    try:
        with smart_open.smart_open(s3_path, 'rb') as f:
            return FileResponse(f, as_attachment=True, filename=dataset.s3_results_file_path)
    except Exception as e:
        logger.error("Error retrieving creation results file from S3: %s" % e)
        return JsonResponse({'error': 'Error retrieving file'}, status=500)

def _process_files(citations_file, authorities_file, dataset, user, citations_dataset_id=None, authorities_dataset_id=None):
    # store file in s3 so we can download when it's being processed
    _datestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _citations_file_name = '%s--%s' % (_datestamp, citations_file.name)
    citations_s3_path = settings.UPLOAD_BULK_CHANGE_PATH + _citations_file_name
    _authorities_file_name = '%s--%s' % (_datestamp, authorities_file.name)
    authorities_s3_path = settings.UPLOAD_BULK_CHANGE_PATH + _authorities_file_name

    _results_name = '%s--%s' % (_datestamp, 'upload_processing_results.csv')

    dataset.citation_file_name = citations_file.name
    dataset.authority_file_name = authorities_file.name
    dataset.s3_citation_file_path = citations_s3_path
    dataset.s3_authority_file_path = authorities_s3_path
    dataset.s3_processing_results_file_path = _results_name
    dataset.save()

    s3_error_path = settings.UPLOAD_BULK_CHANGE_PATH +_results_name

    try:
        with smart_open.smart_open(citations_s3_path, 'wb') as f:
            for line in citations_file:
                f.write(line)
    except Exception as e:
        logger.error("There was an unexpected error uploading the authorities file.", e)
    
    try:   
        with smart_open.smart_open(authorities_s3_path, 'wb') as f:
            for line in authorities_file:
                f.write(line)
    except Exception as e:
        logger.error("There was an unexpected error uploading the authorities file.", e)

    task = AsyncTask.objects.create()
    task.value = dataset.name
    task.created_by = user
    task.task_type = AsyncTask.ASYNC_TASK_TYPE
    task.state = 'PENDING'
    task.save()

    dataset.task = task
    dataset.save()

    logger.error("Authorities file: %s, Citations file: %s" % (authorities_s3_path, citations_s3_path))
    import_records.delay(
        authorities_s3_path,
        citations_s3_path,
        s3_error_path,
        dataset.id,
        task.pk,
        user.id,
        authorities_dataset_id,
        citations_dataset_id,
    )

@require_POST
@user_passes_test(lambda u: u.is_superuser or u.is_staff)
def start_record_creation(request, dataset_id):

    dataset = get_object_or_404(ImportedDataset, pk=dataset_id)

    if dataset.import_task:
        if dataset.import_task.state in [AsyncTask.STATE_PENDING, AsyncTask.STATE_PROCESSING]:
            return redirect('curation:view_imported_dataset', dataset_id=dataset_id)
            
    task = AsyncTask.objects.create()
    task.value = dataset.name
    task.created_by = request.user
    task.task_type = AsyncTask.ASYNC_TASK_TYPE
    task.state = AsyncTask.STATE_PENDING
    task.save()

    dataset.import_task = task
    
    _datestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _results_name = '%s--%s-%s' % (_datestamp, dataset.id, '_import_into_explore_results.csv')
    s3_results_path = settings.BULK_CHANGE_ERROR_PATH + _results_name

    dataset.s3_results_file_path = _results_name
    dataset.save()


    transaction.on_commit(lambda: import_cb_records.delay(task.pk, dataset_id, s3_results_path))

    return redirect('curation:view_imported_dataset', dataset_id=dataset_id)

@require_POST
@user_passes_test(lambda u: u.is_superuser or u.is_staff)
def clear_imported_dataset(request, dataset_id):
    dataset = get_object_or_404(ImportedDataset, pk=dataset_id)
    tenant = cutil.get_tenant(request.user)

    if dataset.owning_tenant != tenant:
        return redirect('curation:view_imported_dataset', dataset_id=dataset_id)

    # delete all imported authorities and citations
    ImportedAuthority.objects.filter(dataset=dataset).delete()
    ImportedCitation.objects.filter(dataset=dataset).delete()
    ImportedAuthorityStatus.objects.filter(dataset=dataset).delete()
    ImportedCitationStatus.objects.filter(dataset=dataset).delete()

    dataset.dataset_status = "COMPLETE"
    dataset.save()
            
    return redirect('curation:view_imported_dataset', dataset_id=dataset_id)