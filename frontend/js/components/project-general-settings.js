export function projectGeneralSettings(initial) {
        var i18n = Object.assign({
            saved: 'Saved successfully.',
            errorWithMessage: 'Error: %(message)s',
            saveFailed: 'Failed to save',
            connectFailed: 'Unable to connect.'
        }, initial.i18n || {});

        return {
            name: initial.name || '',
            description: initial.description || '',
            projectKey: initial.projectKey || '',
            parentId: initial.parentId !== undefined ? initial.parentId : null,
            availableParents: initial.availableParents || [],
            similarIssues: initial.similarIssues !== false,
            typedLinkHints: initial.typedLinkHints !== false,
            graphMetadataKeys: (initial.graphMetadataKeys || []).join(', '),
            agentConfirm: initial.agentConfirm === true,
            // Values the form has no box for (meeting_speaker) stay in the list and are saved back.
            similarLinksCrossProject: initial.similarLinksCrossProject,
            similarLinksMethod: initial.similarLinksMethod,
            similarLinksKeywordThreshold: initial.similarLinksKeywordThreshold,
            peopleEdges: Array.isArray(initial.peopleEdges) ? initial.peopleEdges.slice() : [],
            reportingCurrency: initial.reportingCurrency || '',
            payerDefault: initial.payerDefault || 'none',
            saving: false,
            message: '',

            async save() {
                this.saving = true;
                this.message = '';
                try {
                    var payload = {
                        name: this.name,
                        description: this.description,
                        parent_id: this.parentId,
                        similar_issues: this.similarIssues,
                        typed_link_hints: this.typedLinkHints,
                        graph_metadata_keys: this.graphMetadataKeys.split(',')
                            .map(function (k) { return k.trim(); })
                            .filter(function (k) { return k.length > 0; }),
                        ai_agent_confirm: this.agentConfirm,
                        similar_links_cross_project: this.similarLinksCrossProject,
                        similar_links_method: this.similarLinksMethod,
                        similar_links_keyword_threshold: this.similarLinksKeywordThreshold,
                        graph_people_edges: this.peopleEdges,
                        reporting_currency_code: this.reportingCurrency || null,
                        ai_usage_payer_default: this.payerDefault || 'none'
                    };
                    var res = await spFetch('/api/v1/projects/' + this.projectKey + '/', {
                        method: 'PATCH',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify(payload)
                    });
                    if (res.ok) {
                        this.message = i18n.saved;
                    } else {
                        var data = await res.json();
                        var detail = (data.errors && data.errors[0] && data.errors[0].message) || i18n.saveFailed;
                        this.message = i18n.errorWithMessage.replace('%(message)s', detail);
                    }
                } catch (_e) {
                    this.message = i18n.connectFailed;
                }
                this.saving = false;
            }
        };
    }
