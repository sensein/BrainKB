# -*- coding: utf-8 -*-
# -----------------------------------------------------------------------------
# DISCLAIMER: This software is provided "as is" without any warranty,
# express or implied, including but not limited to the warranties of
# merchantability, fitness for a particular purpose, and non-infringement.
#
# In no event shall the authors or copyright holders be liable for any
# claim, damages, or other liability, whether in an action of contract,
# tort, or otherwise, arising from, out of, or in connection with the
# software or the use or other dealings in the software.
# -----------------------------------------------------------------------------

# @Author  : Tek Raj Chhetri
# @Email   : tekraj@mit.edu
# @Web     : https://tekrajchhetri.com/
# @File    : graph_database_connection_manager.py
# @Software: PyCharm

"""The graph database: QLever, reached through the BrainKB Storage API (core/storage_api.py).

Every query and write in query_service goes through the functions below. The Storage
API checks each request, runs writes as transactions and can limit a query to a list
of graphs. Settings: STORAGE_API_URL, STORAGE_API_TOKEN.
"""
from rdflib import Graph, URIRef, Literal, RDF, XSD
import logging
import sys
import concurrent.futures
from typing import List, Dict, Any
import asyncio

import httpx

from core import storage_api

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# HTTP calls for code that reads the response itself (spaces, provenance,
# search, ingest). They return the Storage API's httpx.Response.
# ---------------------------------------------------------------------------

async def sparql_query_response(query: str, accept: str = "application/sparql-results+json",
                                timeout: float = 60.0) -> httpx.Response:
    """Run a SPARQL query; `accept` picks the result format (JSON for SELECT/ASK, Turtle for CONSTRUCT)."""
    return await storage_api.query_response(query, accept, timeout)


async def sparql_update_response(update: str, timeout: float = 60.0) -> httpx.Response:
    """Run a SPARQL Update."""
    return await storage_api.update_response(update, timeout)


async def graph_store_post_response(graph_iri: str, payload: bytes, content_type: str = "text/turtle",
                                    timeout: float = 60.0) -> httpx.Response:
    """Add triples to a named graph (merges into the graph)."""
    return await storage_api.graph_post_response(graph_iri, payload, content_type, timeout)


def graph_store_endpoint() -> str:
    """Where uploaded files go, for the job record."""
    return storage_api.graph_endpoint()


async def upload_to_graph(graph: str, payload: bytes, content_type: str, timeout: float = 600.0) -> httpx.Response:
    """Ingest: add one file's triples to a named graph."""
    return await storage_api.graph_post_response(graph, payload, content_type, timeout)


def test_connection():
    """True if the Storage API and the database behind it answer."""
    return storage_api.healthy()


def insert_data_gdb(turtle_data):
    """INSERT DATA through the Storage API: one transaction, logged and replayable."""
    try:
        storage_api.update("INSERT DATA {\n%s\n}" % turtle_data)
        return {
            "status": "success",
            "message": "Data inserted to graph database successfully",
        }
    except storage_api.StorageApiError as e:
        logger.error(f"Graph database insert failed: {e}")
        return {"status": "fail", "message": {str(e)}}


async def insert_data_gdb_async(turtle_data):
    """
    Async wrapper for insert_data_gdb that runs the blocking operation in a thread pool.
    This prevents blocking the event loop during long-running database operations.
    """
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, insert_data_gdb, turtle_data)
    return result


def fetch_data_gdb(sparql_query):
    """
    Synchronous function to fetch data from graph database.
    Note: This is a blocking operation. Use fetch_data_gdb_async for async contexts.
    """
    try:
        return {"status": "success", "message": storage_api.query(sparql_query)}
    except storage_api.StorageApiError as e:
        logger.error(f"SPARQL query failed: {e}")
        return {"status": "fail", "message": str(e)}


def fetch_user_query(sparql_query, graphs, federated=False):
    """A user's own SPARQL: it reads only `graphs`, and runs with a token without admin rights
    (with the analyst scope when `federated`). Same result shape as fetch_data_gdb."""
    try:
        return {"status": "success", "message": storage_api.query_as_user(sparql_query, graphs, federated)}
    except storage_api.StorageApiError as e:
        logger.error(f"User SPARQL query failed: {e}")
        return {"status": "fail", "message": str(e), "code": e.code}


async def fetch_user_query_async(sparql_query, graphs, federated=False):
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, fetch_user_query, sparql_query, graphs, federated)


async def fetch_data_gdb_async(sparql_query):
    """
    Async wrapper for fetch_data_gdb that runs the blocking operation in a thread pool.
    This prevents blocking the event loop during SPARQL queries.
    """
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(None, fetch_data_gdb, sparql_query)
    return result


async def check_named_graph_exists(named_graph_iri: str) -> bool:
    """
    Check if a named graph is registered in the metadata graph.
    
    Args:
        named_graph_iri: The IRI of the named graph to check
        
    Returns:
        bool: True if the graph is registered, False otherwise
    """
    METADATA_GRAPH_URI = "https://brainkb.org/metadata/named-graph"
    
    try:
        # Ensure named_graph_iri ends with '/' for consistency
        graph_iri = named_graph_iri
        if not graph_iri.endswith('/'):
            graph_iri = graph_iri + '/'
        
        query = f"""
        ASK WHERE {{
          GRAPH <{METADATA_GRAPH_URI}> {{
            ?s ?p ?o.
            FILTER(?s = <{graph_iri}>)
          }}
        }}
        """
        result = await fetch_data_gdb_async(query)
        
        if isinstance(result, dict):
            return result.get("message", {}).get("boolean", False)
        return False
    except Exception as e:
        logger.error(f"Error checking named graph existence: {e}", exc_info=True)
        return False


def concurrent_query(
    querylist: List[Dict[str, Any]], max_workers: int = None, timeout: int = 10
) -> List[Dict[str, Any]]:
    """
    Executes a list of SPARQL queries concurrently and returns the results with the corresponding query_key.

    :param querylist: List of dictionaries, each containing one key-value pair representing the query.
        Example: [
        {'query_one': 'SELECT ?subject ?predicate ?object\nWHERE {\n  ?subject ?predicate ?object .\n}\nLIMIT 1'},
        {'donor': 'SELECT ?subject ?predicate ?object\n  WHERE {\n ?subject ?predicate ?object .\n FILTER(?subject = <http://example.org/subject1>)\n  }\n  LIMIT 2'},
        {'structure': 'PREFIX bican: <https://identifiers.org/brain-bican/vocab/> \nSELECT DISTINCT (COUNT (?id) as ?count)\nWHERE {\n  ?id bican:structure ?o; \n}\nLIMIT 3'}
        ]
    :param max_workers: Maximum number of worker threads. Defaults to None (automatically determined).
    :param timeout: Time limit for each query in seconds. Defaults to 30 seconds.
    :return: List of dictionaries, where each contains 'query_key' and 'result' for each query.
    """
    results = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        # Create a mapping of futures to their corresponding query_key
        future_to_query_key = {
            executor.submit(fetch_data_gdb, query_value): query_key
            for query_dict in querylist
            for query_key, query_value in query_dict.items()
        }

        for future in concurrent.futures.as_completed(future_to_query_key):
            query_key = future_to_query_key[future]
            try:
                result = future.result(timeout=timeout)
                results.append({query_key: result})
            except concurrent.futures.TimeoutError:
                sys.stdout.write(f"Query timed out for {query_key}")
                results.append({query_key: None})
            except Exception as e:
                sys.stdout.write(f"Error occurred during query execution for {query_key}: {e}")
                results.append(
                    {"query_key": query_key, "result": None}
                )  # Optional: Handle failure case

    return results


def initialize_metadata_graph():
    """
    Check if the metadata named graph exists and create it if it doesn't.
    This should be called once on service startup.
    
    Returns:
        bool: True if metadata graph exists or was created successfully, False otherwise
    """
    import time
    
    metadata_graph_uri = "https://brainkb.org/metadata/named-graph"
    
    # Wait a bit for the Storage API to be ready (if it's starting up)
    max_retries = 5
    retry_delay = 2
    
    for attempt in range(max_retries):
        try:
            # Check if the metadata graph exists
            check_metadata_graph_query = f"""
            ASK WHERE {{
              GRAPH <{metadata_graph_uri}> {{
                ?s ?p ?o.
              }}
            }}
            """
            
            metadata_graph_exists = fetch_data_gdb(check_metadata_graph_query)
            
            # Handle both dict and string responses
            if isinstance(metadata_graph_exists, dict):
                if metadata_graph_exists.get("status") == "success":
                    metadata_exists = metadata_graph_exists.get("message", {}).get("boolean", False)
                else:
                    # Query failed, assume graph doesn't exist
                    metadata_exists = False
            else:
                # If response is not a dict, assume graph doesn't exist
                logger.warning(f"Unexpected response type from fetch_data_gdb: {type(metadata_graph_exists)}")
                metadata_exists = False
            
            if metadata_exists:
                logger.info(f"Metadata graph <{metadata_graph_uri}> already exists.")
                return True
            else:
                # Graph doesn't exist, break and create it
                break
                
        except Exception as e:
            logger.warning(f"Attempt {attempt + 1}/{max_retries}: Could not check metadata graph existence: {str(e)}")
            if attempt < max_retries - 1:
                logger.info(f"Retrying in {retry_delay} seconds...")
                time.sleep(retry_delay)
            else:
                logger.warning("Max retries reached. Will attempt to create metadata graph anyway.")
                metadata_exists = False
    
    # If metadata graph doesn't exist, create it with an initialization triple
    logger.info(f"Metadata graph <{metadata_graph_uri}> does not exist. Creating it...")
    for attempt in range(max_retries):
        try:
            # Create the metadata graph by inserting a minimal initialization statement
            init_graph = Graph()
            init_uri = URIRef(f"{metadata_graph_uri}#init")
            prov_entity = URIRef("http://www.w3.org/ns/prov#Entity")
            dcterms_desc = URIRef("http://purl.org/dc/terms/description")
            
            init_graph.add((init_uri, RDF.type, prov_entity))
            init_graph.add((init_uri, dcterms_desc, 
                           Literal("Metadata graph for BrainKB named graph registry", datatype=XSD.string)))
            
            # Serialize to N-Triples format (s p o .)
            init_nt = init_graph.serialize(format='nt')
            
            # Create SPARQL INSERT DATA query with GRAPH clause
            # Format: INSERT DATA { GRAPH <uri> { triples } }
            insert_query = f"""
            INSERT DATA {{
              GRAPH <{metadata_graph_uri}> {{
                {init_nt}
              }}
            }}
            """
            
            storage_api.update(insert_query)
            logger.debug("Metadata graph insert operation completed")
            
            # Verify the graph was created
            verify_query = f"""
            ASK WHERE {{
              GRAPH <{metadata_graph_uri}> {{
                ?s ?p ?o.
              }}
            }}
            """
            verify_result = fetch_data_gdb(verify_query)
            if isinstance(verify_result, dict) and verify_result.get("status") == "success":
                verified = verify_result.get("message", {}).get("boolean", False)
                if verified:
                    logger.info(f"Metadata graph <{metadata_graph_uri}> created and verified successfully.")
                    return True
            
            logger.warning(f"Metadata graph created but verification failed. Response: {verify_result}")
            return False
            
        except Exception as e:
            logger.error(f"Attempt {attempt + 1}/{max_retries}: Failed to create metadata graph: {str(e)}", exc_info=True)
            if attempt < max_retries - 1:
                logger.info(f"Retrying in {retry_delay} seconds...")
                time.sleep(retry_delay)
            else:
                return False
    
    return False
